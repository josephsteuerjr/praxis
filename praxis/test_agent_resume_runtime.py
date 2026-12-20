from __future__ import annotations

import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agent
import media
import run_context
import run_manager
import run_resume
import telegram_outbox
import workshop


RECOVERY_REASON = "process restarted; no uncertain side effect observed"


class AgentResumeRuntimeTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="praxis-agent-resume-")
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.manager = run_manager.RunManager(self.base)
        self.spool = media.MediaSpool(self.base / "workspace" / "media")
        self.previous_manager = agent._RUN_MANAGER
        self.previous_spool = agent._MEDIA_SPOOL
        agent._RUN_MANAGER = self.manager
        agent._MEDIA_SPOOL = self.spool
        self.addCleanup(self._restore_agent_state)

    def _restore_agent_state(self):
        agent._RUN_MANAGER = self.previous_manager
        agent._MEDIA_SPOOL = self.previous_spool

    def _create(self, suffix: str, *, channel: agent.ChannelContext | None = None,
                history: list[dict] | None = None) -> run_context.RunContext:
        channel = channel or agent.ChannelContext(
            chat_id="100", room_id="100", principal_id="100",
            is_dm=True, owner=True, known=True, addressed=True,
            address_message_id=7, address_kind="direct",
            reply_targets=((7, "Yegor", "continue"),),
        )
        context = run_context.RunContext.create(
            run_id=f"run-agent-resume-{suffix}",
            kind="chat_turn", goal=f"resume {suffix}",
            principal_id=(agent.PRAXIS_SELF_PRINCIPAL if channel.praxis_self
                          else str(channel.principal_id)),
            scope=channel.scope,
            origin_chat_id=channel.chat_id,
            origin_message_ids=agent._run_origin_message_ids(channel),
            delivery_chat_id=channel.chat_id,
            model_profile="voice",
        )
        persisted = self.manager.create(
            context,
            agent._run_context_markdown(
                ctx=channel, kind=context.kind, goal=context.goal,
                conversation="immutable conversation", history=history,
                extra="immutable runtime frame",
            ),
        )
        self.manager.transition(persisted.run_id, "running", expected="pending")
        return self.manager.context(persisted.run_id)

    def _model(self, context: run_context.RunContext, *, blocks: list[dict],
               stop_reason: str, text: str,
               system="exact system", messages: list[dict] | None = None,
               tools: list[dict] | None = None, call_id: str = "model-one",
               guard_outbound: list[media.OutboundMedia] | None = None,
               tool_catalog: list[dict] | None = None) -> None:
        if tools is None:
            names = []
            for block in blocks:
                if block.get("type") == "tool_use" and block.get("name") not in names:
                    names.append(block["name"])
            tools = [{"name": name} for name in names] or [{"name": "fs_read"}]
        model_input = {
            "system": system,
            "messages": list(messages or [{"role": "user", "content": "hello"}]),
            "tools": list(tools),
        }
        if tool_catalog is not None:
            model_input["tool_catalog"] = tool_catalog
        self.manager.store_result(
            context.run_id, json.dumps(model_input, ensure_ascii=False, indent=2),
            call_id=call_id, name="model-input", inline_chars=128,
            media_type="application/json; charset=utf-8",
            event_kind="model_input", idempotent=True,
        )
        self.manager.append_event(
            context.run_id, "model_started", call_id=call_id,
            role="voice", message_count=len(model_input["messages"]),
            tool_count=len(model_input["tools"]),
        )
        output = {
            "text": text, "blocks": blocks, "stop_reason": stop_reason,
            "framework": "test", "model": "test-model", "usage": {},
        }
        self.manager.store_result(
            context.run_id, json.dumps(output, ensure_ascii=False, indent=2),
            call_id=call_id, name="model-output", inline_chars=128,
            media_type="application/json; charset=utf-8",
            event_kind="model_output", idempotent=True,
        )
        self.manager.append_event(
            context.run_id, "model_completed", call_id=call_id,
            role="voice", stop_reason=stop_reason,
        )
        if stop_reason != "tool_use":
            agent._store_outbound_guard_input(
                context.run_id, draft=text,
                conversation="immutable conversation",
                orient="immutable runtime frame", tool_trace="", turn={},
                grounding_images=(), outbound_context="", outbound_images=(),
                repeat_discriminator="|".join(
                    item.queue_id for item in (guard_outbound or ())),
                outbound=list(guard_outbound or ()),
            )

    def _checkpoint(self, context: run_context.RunContext, *, iteration: int,
                    system, messages: list[dict], tools: list[dict],
                    outbound: list[media.OutboundMedia] | None = None) -> None:
        value = {
            "schema": "praxis.tool-loop-checkpoint.v1",
            "iteration": iteration, "system": system,
            "messages": messages, "tools": tools,
            "outbound": [{
                "kind": item.kind, "path": str(item.path), "mime": item.mime,
                "size": item.size, "target_chat_id": item.target_chat_id,
                "scope": item.scope, "caption": item.caption,
                "reply_to_message_id": item.reply_to_message_id,
                "voice_note": item.voice_note, "queue_id": item.queue_id,
                "run_id": item.run_id, "sha256": item.sha256,
                "guard_note": "",
            } for item in (outbound or ())],
        }
        self.manager.store_result(
            context.run_id, json.dumps(value, ensure_ascii=False, indent=2),
            call_id=f"checkpoint-{iteration}", name="tool-loop-checkpoint",
            inline_chars=128, media_type="application/json; charset=utf-8",
            event_kind="run_checkpoint", idempotent=True,
        )

    def _pause(self, context: run_context.RunContext,
               reason: str = RECOVERY_REASON) -> None:
        self.manager.transition(
            context.run_id, "paused", expected="running", reason=reason,
        )

    @staticmethod
    def _guard_passthrough(draft, *_args, **_kwargs):
        return draft

    def test_authored_output_reuses_exact_topic_route_without_voice_model(self):
        channel = agent.ChannelContext(
            chat_id="-10042__topic__101", room_id="-10042",
            principal_id="100", is_dm=False, owner=True, known=True,
            addressed=True, address_message_id=77, address_kind="mention",
            title="Mycelium", size=250,
            reply_targets=((77, "Yegor", "answer here"),),
        )
        context = self._create("authored-topic", channel=channel)
        self._model(
            context, blocks=[{"type": "text", "text": "exact answer"}],
            stop_reason="end_turn", text="exact answer",
        )
        self._pause(context)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ) as guard, \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "authored_output")
        self.assertTrue(report["lease_acquired"])
        self.assertEqual(guard.call_count, 1)
        intent = next(
            row for row in self.manager.events(context.run_id)
            if row.get("tool") == "telegram.deliver"
        )
        args = intent["args"]
        self.assertEqual(args["chat_id"], "-10042__topic__101")
        self.assertEqual(args["text_plan"]["peer_id"], "-10042")
        self.assertEqual(args["text_plan"]["topic_id"], 101)
        self.assertEqual(args["text_plan"]["chunks"][0]["reply_to"], 77)
        self.assertEqual(args["text_plan"]["chunks"][0]["text"], "exact answer")

    def test_authored_output_without_delivery_chat_fails_terminally(self):
        channel = agent.ChannelContext(
            chat_id=None, room_id=None, principal_id=agent.PRAXIS_SELF_PRINCIPAL,
            is_dm=True, owner=False, known=True, addressed=True,
            _scope_override="owner",
        )
        context = self._create("undeliverable-authored-output", channel=channel)
        self._model(
            context, blocks=[{"type": "text", "text": "private reflection"}],
            stop_reason="end_turn", text="private reflection",
        )
        self._pause(context)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            first = agent.resume_durable_run(context.run_id)
            second = agent.resume_durable_run(context.run_id)

        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["run_status"], "failed")
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "failed")
        self.assertEqual(second["plan_kind"], "not_resumable")
        self.assertEqual(second["status"], "noop")
        self.assertFalse(second["lease_acquired"])
        self.assertEqual(
            sum(row.get("control_action") == "resume_claim"
                for row in self.manager.events(context.run_id)),
            1,
        )

    def test_guard_receipt_survives_failure_and_is_not_authored_again(self):
        context = self._create("guard-receipt")
        self._model(
            context, blocks=[{"type": "text", "text": "persist me"}],
            stop_reason="end_turn", text="persist me",
        )
        self._pause(context)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ) as guard, \
                mock.patch.object(
                    agent, "run_delivery_started", side_effect=RuntimeError("crash gap"),
                ):
            first = agent.resume_durable_run(context.run_id)
        self.assertEqual(first["status"], "failed")
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "paused")
        self.assertEqual(guard.call_count, 1)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply",
                    side_effect=AssertionError("guard receipt was not reused"),
                ), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            second = agent.resume_durable_run(context.run_id)

        self.assertEqual(second["status"], "completed")
        receipts = [row for row in self.manager.events(context.run_id)
                    if row.get("kind") == "outbound_guard_result"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["call_id"], f"outbound-guard-v2:{context.run_id}")

    def test_dm_legacy_v1_guard_receipt_is_ignored_and_guard_reruns_from_input(self):
        context = self._create("legacy-guard-policy")
        draft = "authored under durable input"
        self._model(
            context, blocks=[{"type": "text", "text": draft}],
            stop_reason="end_turn", text=draft,
        )
        self.manager.store_result(
            context.run_id,
            json.dumps({
                "schema": "praxis.outbound-guard-result.v1",
                "draft_sha256": hashlib.sha256(draft.encode("utf-8")).hexdigest(),
                "text": "OLD COERCIVE SANITIZED TEXT",
                "media_queue_ids": [],
            }, ensure_ascii=False),
            call_id=f"outbound-guard:{context.run_id}", name="outbound-guard",
            media_type="application/json; charset=utf-8",
            event_kind="outbound_guard_result", idempotent=True,
        )
        self._pause(context)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", return_value="fresh policy text",
                ) as guard, \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["status"], "completed")
        guard.assert_called_once()
        receipts = [row for row in self.manager.events(context.run_id)
                    if row.get("kind") == "outbound_guard_result"]
        self.assertEqual(
            [row["call_id"] for row in receipts],
            [f"outbound-guard:{context.run_id}",
             f"outbound-guard-v2:{context.run_id}"],
        )
        intent = next(row for row in self.manager.events(context.run_id)
                      if row.get("tool") == "telegram.deliver")
        self.assertEqual(intent["args"]["text_plan"]["chunks"][0]["text"],
                         "fresh policy text")

    def test_group_legacy_v1_guard_receipt_is_reused_exactly(self):
        channel = agent.ChannelContext(
            chat_id="-10042", room_id="-10042", principal_id="100",
            is_dm=False, owner=True, known=True, addressed=True,
            address_message_id=77, address_kind="mention",
            reply_targets=((77, "Yegor", "continue"),),
        )
        context = self._create("legacy-group-policy", channel=channel)
        draft = "group authored draft"
        legacy_guarded = "EXACT LEGACY GROUP DECISION"
        self._model(
            context, blocks=[{"type": "text", "text": draft}],
            stop_reason="end_turn", text=draft,
        )
        self.manager.store_result(
            context.run_id,
            json.dumps({
                "schema": "praxis.outbound-guard-result.v1",
                "draft_sha256": hashlib.sha256(draft.encode("utf-8")).hexdigest(),
                "text": legacy_guarded,
                "media_queue_ids": [],
            }, ensure_ascii=False),
            call_id=f"outbound-guard:{context.run_id}", name="outbound-guard",
            media_type="application/json; charset=utf-8",
            event_kind="outbound_guard_result", idempotent=True,
        )
        self._pause(context)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply",
                    side_effect=AssertionError("group v1 receipt must be reused"),
                ), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["status"], "completed")
        receipts = [row for row in self.manager.events(context.run_id)
                    if row.get("kind") == "outbound_guard_result"]
        self.assertEqual([row["call_id"] for row in receipts],
                         [f"outbound-guard:{context.run_id}"])
        intent = next(row for row in self.manager.events(context.run_id)
                      if row.get("tool") == "telegram.deliver")
        self.assertEqual(intent["args"]["text_plan"]["chunks"][0]["text"],
                         legacy_guarded)

    def test_checkpoint_continuation_receives_exact_state_and_iteration(self):
        context = self._create("checkpoint")
        system = [{"type": "text", "text": "cached exact system"}]
        messages = [{"role": "user", "content": "after prior tools"}]
        tools = [{"name": "fs_read", "description": "exact tool schema"}]
        self._checkpoint(
            context, iteration=9, system=system, messages=messages, tools=tools,
        )
        self._pause(context)

        captured = {}

        def terminal(**kwargs):
            captured.update(kwargs)
            return "continued exactly"

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(agent, "_terminal_tool_loop", side_effect=terminal):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "continue_checkpoint")
        self.assertEqual(captured["start_iteration"], 9)
        self.assertEqual(captured["system"], system)
        self.assertEqual(captured["messages"], messages)
        self.assertEqual(captured["tools"], tools)
        self.assertIsNone(captured["max_iters"])

    def test_mail_resume_preserves_restriction_even_for_previous_candidate_snapshot(self):
        from types import SimpleNamespace

        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                channel = agent.ChannelContext(
                    principal_id=agent.PRAXIS_SELF_PRINCIPAL,
                    origin_text=agent._MAIL_EVENT_ORIGIN, _scope_override="owner",
                    unattended_mail=not legacy,
                )
                context = agent._create_durable_run(
                    ctx=channel, kind="task_window", goal="Mail observation",
                    conversation="Synthetic mail", run_id=f"run-mail-resume-{legacy}",
                )
                self._checkpoint(context, iteration=1, system="test", messages=[
                    {"role": "user", "content": "Synthetic mail"},
                ], tools=[agent.SEND_EMAIL_TOOL, agent.MAIL_READ_TOOL, agent.MAIL_DRAFT_TOOL])
                self._pause(context)
                terminal = SimpleNamespace(stop_reason="end_turn", text="Read only", blocks=[])
                with mock.patch.object(agent, "_model_call", return_value=terminal) as model, \
                        mock.patch.object(agent.mailer, "send") as send, \
                        mock.patch.object(agent, "guard_outbound_reply") as outbound:
                    report = agent.resume_durable_run(context.run_id)
                self.assertEqual(report["plan_kind"], "continue_checkpoint")
                self.assertEqual(self.manager.manifest(context.run_id)["status"], "done", report)
                self.assertEqual({tool["name"] for tool in model.call_args.args[2]},
                                 {"mail_read", "mail_draft_reply"})
                send.assert_not_called()
                outbound.assert_not_called()

    def test_mail_resume_refuses_previously_offered_pending_send(self):
        from types import SimpleNamespace

        channel = agent.ChannelContext(principal_id=agent.PRAXIS_SELF_PRINCIPAL,
                                       origin_text=agent._MAIL_EVENT_ORIGIN, _scope_override="owner")
        context = agent._create_durable_run(ctx=channel, kind="task_window", goal="Mail observation",
                                            conversation="Synthetic mail", run_id="run-mail-old-send")
        self._model(context, blocks=[{"type": "tool_use", "name": "send_email", "id": "old-send",
                                     "input": {"to": "recipient@example.invalid"}}],
                    stop_reason="tool_use", text="", tools=[agent.SEND_EMAIL_TOOL])
        self._pause(context)
        terminal = SimpleNamespace(stop_reason="end_turn", text="Local observation", blocks=[])
        with mock.patch.object(agent.mailer, "send") as send, \
                mock.patch.object(agent, "guard_outbound_reply") as outbound, \
                mock.patch.object(agent, "_model_call", return_value=terminal) as model:
            report = agent.resume_durable_run(context.run_id)
        send.assert_not_called()
        outbound.assert_not_called()
        model.assert_called_once()
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(report["phase"], "continue_tool_response")
        self.assertEqual(self.manager.manifest(context.run_id)["terminal"], {
            "status": "done", "reason": "recovered unattended mail observation",
        })
        self.assertFalse(self.manager.outstanding_tools(context.run_id))
        rows = [row for row in self.manager.events(context.run_id, strict=True)
                if row.get("call_id") == "old-send"]
        self.assertEqual([row["kind"] for row in rows], [
            "tool_started", "tool_result", "tool_model_response",
        ])
        self.assertIs(rows[0]["side_effect"], False)
        self.assertNotIn("idempotency_key", rows[0])
        self.assertEqual(rows[1]["name"], "send_email")
        self.assertEqual(rows[1]["metadata"], {
            "schema": "praxis.tool-result.metadata.v1", "outbound": [], "outcome": "refused",
        })
        self.assertEqual(run_resume.read_full_result_bytes(self.manager, context.run_id,
                         rows[1]["result"], max_bytes=512).decode("utf-8"),
                         agent._MAIL_EVENT_TOOL_REFUSAL)

    def _mail_run_with_started_send(self, run_id: str, *, side_effect: bool):
        channel = agent.ChannelContext(principal_id=agent.PRAXIS_SELF_PRINCIPAL,
                                       origin_text=agent._MAIL_EVENT_ORIGIN, _scope_override="owner")
        context = agent._create_durable_run(ctx=channel, kind="task_window", goal="Mail observation",
                                            conversation="Synthetic mail", run_id=run_id)
        denied = {"to": "recipient@example.invalid"}
        self._model(context, blocks=[{"type": "tool_use", "name": "send_email", "id": "gap-send",
                                      "input": dict(denied)}],
                    stop_reason="tool_use", text="", tools=[agent.SEND_EMAIL_TOOL])
        # The crash gap: the start landed, its result did not.
        self.manager.start_tool(
            context.run_id, "gap-send", "send_email",
            agent._durable_tool_input("send_email", denied), side_effect=side_effect,
            idempotency_key="telegram-outbox:other-run:tool:gap-send" if side_effect else "")
        self._pause(context)
        return self.manager.context(run_id)

    def test_inert_refusal_start_without_its_result_is_completed_receipt_only(self):
        from types import SimpleNamespace

        context = self._mail_run_with_started_send("run-mail-inert-gap", side_effect=False)
        terminal = SimpleNamespace(stop_reason="end_turn", text="Local observation", blocks=[])
        with mock.patch.object(agent.mailer, "send") as send, \
                mock.patch.object(agent, "guard_outbound_reply") as outbound, \
                mock.patch.object(agent, "_call_tool_with_ceiling") as hand, \
                mock.patch.object(agent, "_model_call", return_value=terminal) as model:
            report = agent.resume_durable_run(context.run_id)
        send.assert_not_called()
        outbound.assert_not_called()
        hand.assert_not_called()  # receipt-only: the denied hand is never invoked
        model.assert_called_once()
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(self.manager.manifest(context.run_id)["terminal"], {
            "status": "done", "reason": "recovered unattended mail observation",
        })
        self.assertFalse(self.manager.outstanding_tools(context.run_id))
        rows = [row for row in self.manager.events(context.run_id, strict=True)
                if row.get("call_id") == "gap-send"]
        self.assertEqual([row["kind"] for row in rows], [
            "tool_started", "tool_result", "tool_model_response",
        ])
        self.assertIs(rows[0]["side_effect"], False)
        self.assertNotIn("idempotency_key", rows[0])
        self.assertEqual(rows[1]["name"], "send_email")
        self.assertEqual(rows[1]["metadata"], {
            "schema": "praxis.tool-result.metadata.v1", "outbound": [], "outcome": "refused",
        })
        self.assertEqual(run_resume.read_full_result_bytes(self.manager, context.run_id,
                         rows[1]["result"], max_bytes=512).decode("utf-8"),
                         agent._MAIL_EVENT_TOOL_REFUSAL)

    def test_effectful_start_of_a_denied_hand_stays_held(self):
        from types import SimpleNamespace

        context = self._mail_run_with_started_send("run-mail-effectful", side_effect=True)
        terminal = SimpleNamespace(stop_reason="end_turn", text="Local observation", blocks=[])
        with mock.patch.object(agent.mailer, "send") as send, \
                mock.patch.object(agent, "guard_outbound_reply") as outbound, \
                mock.patch.object(agent, "_call_tool_with_ceiling") as hand, \
                mock.patch.object(agent, "_model_call", return_value=terminal) as model:
            report = agent.resume_durable_run(context.run_id)
        self.assertEqual(report["status"], "failed", report)
        self.assertEqual(report["phase"], "replay_outstanding_tool:gap-send")
        send.assert_not_called()
        outbound.assert_not_called()
        hand.assert_not_called()
        model.assert_not_called()
        # Nothing is invented about a start whose effect may have happened.
        kinds = [row["kind"] for row in self.manager.events(context.run_id, strict=True)
                 if row.get("call_id") == "gap-send"]
        self.assertEqual(kinds, ["tool_started"])
        self.assertIn("gap-send", self.manager.outstanding_tools(context.run_id))
        self.assertEqual(str(self.manager.manifest(context.run_id).get("status") or ""), "paused")

    def test_served_receipt_real_resume_rolls_back_without_repeating_effect(self):
        import copy
        import os
        from types import SimpleNamespace
        import frame_measure
        import frame_serve

        channel = agent.ChannelContext(chat_id="100", principal_id="100",
                                       is_dm=True, owner=True, known=True)
        context = self._create("served-receipt", channel=channel)
        live = [{"type": "text", "text": "LIVE SYSTEM",
                 "cache_control": {"type": "ephemeral"}}]
        messages = [{"role": "user", "content": "send once"}]
        tools = [{"name": "send_message", "input_schema": {"type": "object"}}]
        use = {"type": "tool_use", "id": "sent", "name": "send_message",
               "input": {"to": "42", "text": "ping"}}
        first = SimpleNamespace(blocks=[use], text="", stop_reason="tool_use")
        final = SimpleNamespace(blocks=[{"type": "text", "text": "Done."}],
                                text="Done.", stop_reason="end_turn")
        seen = []

        def provider(*args, **kwargs):
            seen.append(copy.deepcopy(kwargs))
            return first if len(seen) == 1 else final

        self.enterContext(mock.patch.object(frame_serve.frame_shadow, "_read", return_value="K"))
        prefix = frame_serve.frame_shadow._zone_k() + frame_serve.frame_shadow._SEP_E
        effect = mock.Mock(return_value="sent once")
        with mock.patch.dict(os.environ, PRAXIS_FRAME_V6="serve",
                             PRAXIS_FRAME_V6_STREAMS="dm-100", PRAXIS_OWNER_ID="100"), \
                mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(frame_measure, "assemble", return_value={"system": prefix + "E T"}), \
                mock.patch.object(agent.llm, "chat", side_effect=provider), \
                mock.patch.object(agent, "guard_outbound_reply", side_effect=self._guard_passthrough), \
                mock.patch.dict(agent.TOOL_IMPL, {"send_message": effect}):
            with run_context.bind_run(context), \
                    frame_serve.bind(system=live, ctx=channel, dynamic="TRANSPORT"):
                agent._model_call(live, messages, tools)
            # Crash after an external effect and its durable receipt, before continuation.
            self.manager.start_tool(context.run_id, "sent", "send_message", use["input"],
                                    side_effect=True, idempotency_key="synthetic-send-once")
            result = effect(**use["input"])
            ref = self.manager.store_result(context.run_id, result, call_id="sent",
                                            name="send_message", idempotent=True)
            self._pause(context)
            report = agent.resume_durable_run(context.run_id)
            agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "replay_model_tool_response")
        self.assertTrue(report["lease_acquired"])
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[0]["system"].startswith(prefix))
        self.assertEqual(seen[1]["system"], live)
        self.assertEqual(seen[1]["tools"], tools)
        self.assertEqual(seen[1]["messages"][:-2], messages)
        self.assertEqual(seen[1]["messages"][-2], {"role": "assistant", "content": [use]})
        result_block = seen[1]["messages"][-1]["content"][0]
        self.assertEqual(result_block["tool_use_id"], "sent")
        self.assertIn(ref["result_id"], result_block["content"])
        effect.assert_called_once_with(**use["input"])
        events = self.manager.events(context.run_id)
        inputs = [e for e in events if e.get("kind") == "model_input"]
        self.assertEqual(len(inputs), 2)
        saved = [run_resume.read_full_json_result(self.manager, context.run_id, e["result"])
                 for e in inputs]
        self.assertEqual(saved[0]["system"], seen[0]["system"])
        self.assertEqual(saved[0]["frame_v6_live_system"], live)
        self.assertEqual(inputs[0]["metadata"]["frame_serve"]["served_variant"], "v6")
        self.assertEqual(saved[1]["system"], live)
        self.assertNotIn("frame_v6_live_system", saved[1])
        self.assertEqual(sum(e.get("kind") == "tool_result" and e.get("call_id") == "sent"
                             for e in events), 1)
        self.assertEqual(sum(e.get("tool") == "telegram.deliver" for e in events), 1)

    def test_tool_replay_reuses_completed_and_runs_only_safe_calls(self):
        context = self._create("tool-replay")
        blocks = [
            {"type": "tool_use", "id": "done", "name": "fs_read",
             "input": {"path": "done.txt", "optional": None}},
            {"type": "tool_use", "id": "outstanding", "name": "fs_read",
             "input": {"path": "outstanding.txt"}},
            {"type": "tool_use", "id": "pending", "name": "fs_read",
             "input": {"path": "pending.txt"}},
        ]
        self._model(context, blocks=blocks, stop_reason="tool_use", text="")
        self.manager.start_tool(
            context.run_id, "done", "fs_read", {"path": "done.txt"},
            side_effect=False,
        )
        done_ref = self.manager.store_result(
            context.run_id, "durable completed result", call_id="done",
            name="fs_read", idempotent=True,
        )
        self.manager.start_tool(
            context.run_id, "outstanding", "fs_read",
            {"path": "outstanding.txt"}, side_effect=False,
        )
        self._pause(context)
        invoked: list[str] = []
        continued = {}

        def fs_read(path):
            invoked.append(path)
            return f"fresh {path}"

        def terminal(**kwargs):
            continued.update(kwargs)
            return "tool batch continued"

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(agent, "_terminal_tool_loop", side_effect=terminal), \
                mock.patch.dict(agent.TOOL_IMPL, {"fs_read": fs_read}):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "replay_model_tool_response")
        self.assertEqual(invoked, ["outstanding.txt", "pending.txt"])
        self.assertEqual(
            len([row for row in self.manager.events(context.run_id)
                 if row.get("call_id") == "done" and row.get("kind") == "tool_result"]),
            1,
        )
        user_blocks = continued["messages"][-1]["content"]
        done_block = next(row for row in user_blocks
                          if row.get("tool_use_id") == "done")
        self.assertIn(done_ref["result_id"], done_block["content"])
        self.assertEqual(continued["start_iteration"], 1)

    def _pointer(self, context, name, args, *, catalog=None):
        self._model(
            context, blocks=[{"type": "tool_use", "name": "call", "id": "pointer",
                              "input": {"name": name, "args_json": args}}],
            stop_reason="tool_use", text="", tools=[{"name": "call"}],
            tool_catalog=[{"name": name}] if catalog is None else catalog,
        )

    def _resume_pointer(self, context, implementations):
        continued = {}

        def terminal(**kwargs):
            continued.update(kwargs)
            continued["catalog"] = agent._catalog_for_turn()
            return "pointer continued"

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(agent, "guard_outbound_reply", side_effect=self._guard_passthrough), \
                mock.patch.object(agent, "_terminal_tool_loop", side_effect=terminal), \
                mock.patch.dict(agent.TOOL_IMPL, implementations):
            report = agent.resume_durable_run(context.run_id)
        events = [row for row in self.manager.events(context.run_id)
                  if row.get("call_id") == "pointer"]
        return report, continued, events

    def _assert_fs_pointer_resumes(self, *, started):
        context = self._create(f"pointer-fs-started-{started}")
        args = {"path": "fixture.txt"}
        self._pointer(context, "fs_read", json.dumps(dict(args, optional=None)))
        if started:
            self.manager.start_tool(context.run_id, "pointer", "fs_read", args, side_effect=False)
        self._pause(context)
        plan = run_resume.plan_resume(self.manager, context.run_id)
        read = mock.Mock(return_value="pointer fixture")
        # A saved pointer must remain replayable when today's flag and catalog differ.
        with mock.patch.object(agent, "tool_pointers_enabled", return_value=True):
            report, continued, events = self._resume_pointer(context, {"fs_read": read})
        observed = [(row["kind"], row.get("tool") or row.get("name")) for row in events
                    if row["kind"] in {"tool_started", "tool_result"}]
        self.assertEqual(
            (plan.kind, [(call.name, call.input, call.state) for call in plan.tool_calls], observed),
            ("replay_model_tool_response",
             [("fs_read", args, "outstanding" if started else "pending_start")],
             [("tool_started", "fs_read"), ("tool_result", "fs_read")]),
            (plan.reason, report),
        )
        read.assert_called_once_with(path="fixture.txt")
        self.assertEqual(continued["catalog"], {"fs_read": {"name": "fs_read"}})
        self.assertEqual(continued["messages"][-2]["content"][0]["name"], "call")
        self.assertEqual(continued["messages"][-1]["content"][0]["tool_use_id"], "pointer")

    def test_pointer_resume_before_inner_start(self):
        self._assert_fs_pointer_resumes(started=False)

    def test_pointer_resume_after_inner_start(self):
        self._assert_fs_pointer_resumes(started=True)

    def test_interrupted_pointer_model_request_continues_saved_checkpoint(self):
        context = self._create("pointer-interrupted-model")
        tools = [agent.CALL_TOOL]
        catalog = [{"name": "fs_read", "description": "saved schema"}]
        messages = [{"role": "user", "content": "continue from the saved model input"}]
        channel = agent.ChannelContext(chat_id="100", owner=True, is_dm=True)
        with run_context.bind_run(context), agent._bind_tool_catalog(channel, catalog):
            agent._persist_tool_loop_checkpoint(
                current=context, iteration=1, system="original", messages=messages, tools=tools,
            )
            with mock.patch.object(agent.llm, "chat", side_effect=RuntimeError("interrupted provider")):
                with self.assertRaisesRegex(RuntimeError, "interrupted provider"):
                    agent._model_call("original", messages, tools)
        self._pause(context)
        read = mock.Mock()
        report, continued, events = self._resume_pointer(context, {"fs_read": read})
        self.assertEqual(report["plan_kind"], "continue_checkpoint", report)
        self.assertEqual(continued["catalog"], {"fs_read": catalog[0]})
        self.assertEqual(continued["messages"], messages)
        self.assertEqual(continued["tools"], tools)
        self.assertEqual(events, [])
        read.assert_not_called()

    def _nested_real(self, early):
        channel = agent.ChannelContext(chat_id="100", room_id="100", principal_id="100",
                                       owner=True, known=True, is_dm=True, addressed=True)
        ctx = self._create(f"hand-{early}", channel=channel)
        catalog = [{"name": t, "description": t, "input_schema":{"type":"object"}}
                   for t in ("python", "send_file")]
        code = ("import time\ntry:\n h.hand('send_file',path='fixture.png',to='100')\n"
                "except Exception as e:\n print('NESTED_WAIT',e)\ntime.sleep(.18)\nprint('REAL_END')")
        block = {"type":"tool_use","id":"script","name":"python",
                 "input":{"code":code,"cwd":str(self.base),"timeout":8}}
        response = SimpleNamespace(blocks=[block],text="",stop_reason="tool_use")
        attempts = []
        def send_file(path,to):
            ex = agent._TOOL_EXECUTION.get()
            key = ex["idempotency_key"]
            rid = telegram_outbox.stable_random_id(key)
            attempts.append(dict(state="accepted",run_id=ctx.run_id,call_id=ex["call_id"],
                purpose="tool:send_file",kind="file",key=key,random_id=rid,peer_id=100,
                receipt=dict(random_id=rid,message_id=1234),payload=dict(visible_filename=path)))
            raise agent.DurableSideEffectPending(key,"fixture offline")
        def accept():
            with mock.patch.object(agent,"project_direct_outbox_acceptance",return_value=True):
                self.assertTrue(agent.run_direct_outbox_accepted(attempts[0]))
        original = agent._AgentHandRuntime._pause_pending_outbox
        def pause(inner,*a,**kw):
            original(inner,*a,**kw)
            if early:
                accept()
        token = agent._TURN_CHANNEL.set(channel)
        self.addCleanup(agent._TURN_CHANNEL.reset,token)
        with run_context.bind_run(ctx), agent._bind_tool_catalog(channel,catalog), \
                mock.patch.object(agent, "BASE",self.base), mock.patch.object(agent.social,"owner_id",return_value="100"), \
                mock.patch.object(agent, "_pre_shell_dirt",return_value={}), \
                mock.patch.object(agent, "_autocommit_self_edit"), \
                mock.patch.object(agent.selfgit, "safety_point"), \
                mock.patch.object(agent.llm,"chat",return_value=response), \
                mock.patch.object(agent._AgentHandRuntime,"_pause_pending_outbox",pause), \
                mock.patch.object(agent,"TOOL_CEILING_SEC",10), \
                mock.patch.dict(agent.TOOL_IMPL,{"send_file":send_file}):
            try:
                agent._terminal_tool_loop(system="fixture",messages=[{"role":"user","content":"fixture"}],
                                          tools=catalog,max_iters=1)
            except agent.RunStopped:
                pass
            else:
                self.fail(str([r.get("result",{}).get("inline") for r in self.manager.events(ctx.run_id) if r["kind"]=="tool_result"])[:500])
        self.assertEqual(len(attempts),1)
        self.assertEqual(self.manager.manifest(ctx.run_id)['status'],'paused')
        if not early:
            self.assertEqual(list(self.manager.outstanding_tools(ctx.run_id)),[attempts[0]['call_id']])
            self.assertNotEqual(run_resume.plan_resume(self.manager,ctx.run_id).kind,"replay_model_tool_response")
            accept()
        accept()
        self.assertFalse(self.manager.outstanding_tools(ctx.run_id))
        match = (ctx.run_id, attempts[0]["call_id"], "send_file")
        with mock.patch.object(agent, "resume_durable_run", return_value={"status":"ok"}) as enter, \
                mock.patch.object(self.manager, "live_run_ids", side_effect=AssertionError("broad scan")):
            for hint in [(ctx.run_id, "wrong", "send_file"), (*match[:2], "send_media")]:
                self.assertEqual(agent.resume_durable_runs(limit=1, transport_receipt=hint),[])
            control = {"status":"paused","control":{"action":"pause"}}
            with mock.patch.object(self.manager, "manifest", return_value=control):
                self.assertEqual(agent.resume_durable_runs(limit=1, transport_receipt=match),[])
            enter.assert_not_called()
            self.assertTrue(agent.resume_durable_runs(limit=1, transport_receipt=match))
            enter.assert_called_once_with(ctx.run_id)
        fail = mock.Mock(side_effect=AssertionError("effect replay"))
        report, restored, _ = self._resume_pointer(ctx,{"python":fail,"send_file":fail})
        self.assertEqual(report["status"],"completed",report)
        fail.assert_not_called()
        text = next(b["content"] for b in restored["messages"][-1]["content"] if b.get("tool_use_id")=="script")
        self.assertIn("REAL_END",text)
        self.assertEqual(text.count("message_id=1234"),1)
        self.assertIn("Do not resend",text)

    def test_nested_live_early(self):
        self._nested_real(True)

    def test_nested_live_late(self):
        self._nested_real(False)

    def test_pointer_recovers_keyed_effect_and_reuses_result(self):
        class SimulatedCrash(BaseException):
            pass

        args = {"to": "42", "text": "synthetic effect"}
        catalog = [{"name": "send_message", "description": "saved send schema"}]
        channel = agent.ChannelContext(chat_id="100", owner=True, is_dm=True)
        for result_persisted in (False, True):
            with self.subTest(result_persisted=result_persisted):
                context = self._create(f"pointer-keyed-{result_persisted}")
                block = {"type": "tool_use", "name": "call", "id": "pointer",
                         "input": {"name": "send_message", "args_json": json.dumps(args)}}
                response = SimpleNamespace(blocks=[block], text="", stop_reason="tool_use")
                key = f"telegram-outbox:{context.run_id}:tool:pointer"
                attempts = []
                effects = {}

                def send_message(to, text):
                    execution = agent._TOOL_EXECUTION.get()
                    attempts.append((execution["idempotency_key"], execution.get("replay", "")))
                    if execution["idempotency_key"] not in effects:
                        effects[execution["idempotency_key"]] = (to, text)
                    return "one accepted effect"

                store_result = self.manager.store_result

                def store_with_crash(*values, **kwargs):
                    if kwargs.get("call_id") == "pointer" and kwargs.get("name") == "send_message":
                        if result_persisted:
                            store_result(*values, **kwargs)
                        raise SimulatedCrash
                    return store_result(*values, **kwargs)

                with run_context.bind_run(context), agent._bind_tool_catalog(channel, catalog), \
                        mock.patch.object(agent.llm, "chat", return_value=response), \
                        mock.patch.dict(agent.TOOL_IMPL, {"send_message": send_message}), \
                        mock.patch.object(self.manager, "store_result", side_effect=store_with_crash):
                    with self.assertRaises(SimulatedCrash):
                        agent._terminal_tool_loop(
                            system="original", messages=[{"role": "user", "content": "fixture"}],
                            tools=[agent.CALL_TOOL], max_iters=1,
                        )
                self._pause(context)
                plan = run_resume.plan_resume(self.manager, context.run_id)
                self.assertEqual(plan.kind, "replay_model_tool_response", plan.reason)
                self.assertEqual(plan.model_input["tool_catalog"], catalog)
                self.assertEqual(plan.tool_calls[0].replay_basis,
                                 "" if result_persisted else "idempotency_key")
                with mock.patch.object(agent, "tool_pointers_enabled", return_value=False):
                    report, continued, events = self._resume_pointer(context, {"send_message": send_message})
                self.assertEqual(report["status"], "completed", report)
                self.assertEqual(attempts, [(key, "")] if result_persisted else
                                 [(key, ""), (key, "idempotency_key")])
                self.assertEqual(effects, {key: ("42", "synthetic effect")})
                start, result = [row for row in events if row["kind"] in {"tool_started", "tool_result"}]
                self.assertEqual((start["tool"], start["args"], start["idempotency_key"]),
                                 ("send_message", args, key))
                self.assertEqual(result["name"], "send_message")
                if result_persisted:
                    self.assertEqual(result["result"], plan.tool_calls[0].result_ref)
                self.assertEqual(continued["messages"][-2]["content"], [block])
                self.assertIn(result["result"]["result_id"],
                              continued["messages"][-1]["content"][0]["content"])

    def test_unknown_pointer_effect_is_in_doubt(self):
        args = {"path": "fixture.txt", "content": "write once"}
        for restart in (False, True):
            with self.subTest(restart=restart):
                context = self._create(f"pointer-unknown-effect-{restart}")
                self._pointer(context, "fs_write", args)
                write = mock.Mock()
                self.manager.start_tool(context.run_id, "pointer", "fs_write", args, side_effect=True)
                write(**args)  # Simulate an effect with no receipt at the crash boundary.
                if restart:
                    recovered, = self.manager.recover(run_ids=[context.run_id])
                    self.assertEqual(recovered["to"], "in_doubt")
                    self.assertEqual(self.manager.context(context.run_id).status, "in_doubt")
                else:
                    self._pause(context)
                report, continued, events = self._resume_pointer(context, {"fs_write": write})
                self.assertEqual(report["plan_kind"], "in_doubt", report)
                self.assertFalse(report["lease_acquired"])
                self.assertEqual(continued, {})
                self.assertEqual([row["kind"] for row in events], ["tool_started"])
                write.assert_called_once_with(**args)

    def test_pointer_rejects_key_from_a_different_intent(self):
        context = self._create("pointer-wrong-key")
        args = {"to": "42", "text": "key fixture"}
        self._pointer(context, "send_message", args)
        self.manager.start_tool(context.run_id, "pointer", "send_message", args, side_effect=True,
                                idempotency_key=f"telegram-outbox:{context.run_id}:tool:other")
        self._pause(context)
        send = mock.Mock()
        report, continued, events = self._resume_pointer(context, {"send_message": send})
        self.assertIn("keyed replay lost its idempotency evidence", report["reason"])
        self.assertEqual(continued, {})
        self.assertEqual([row["kind"] for row in events], ["tool_started"])
        send.assert_not_called()

    def test_unavailable_pointer_implementation_is_reported_before_lease(self):
        context = self._create("pointer-missing")
        self._pointer(context, "fs_read", {"path": "fixture.txt"})
        self._pause(context)
        report, continued, events = self._resume_pointer(context, {"fs_read": None})
        self.assertIn("unavailable tool implementations: fs_read", report["reason"])
        self.assertFalse(report["lease_acquired"])
        self.assertEqual(continued, {})
        self.assertEqual(events, [])

    def test_wrapped_account_critical_args_remain_redacted_and_unreplayable(self):
        context = self._create("pointer-critical")
        marker = "SYNTHETIC_TEST_CODE"
        args = {"action": "call", "request": "auth.SignInRequest",
                "params": {"phone_code": marker}}
        catalog = [{"name": "yegor_mtproto"}]
        block = {"type": "tool_use", "name": "call", "id": "pointer",
                 "input": {"name": "yegor_mtproto", "args_json": json.dumps(args)}}
        response = SimpleNamespace(blocks=[block], text=marker, stop_reason="tool_use")
        channel = agent.ChannelContext(chat_id="100", owner=True, is_dm=True)
        with run_context.bind_run(context), agent._bind_tool_catalog(channel, catalog), \
                mock.patch.object(agent.llm, "chat", return_value=response):
            agent._model_call("original", [{"role": "user", "content": "fixture"}], [agent.CALL_TOOL])
        self._pause(context)
        plan = run_resume.plan_resume(self.manager, context.run_id)
        self.assertEqual(plan.kind, "replay_model_tool_response", plan.reason)
        self.assertNotIn(marker, json.dumps(plan.model_output))
        redacted = plan.tool_calls[0].input
        self.assertEqual(redacted, agent._durable_tool_input("yegor_mtproto", args))
        critical = mock.Mock()
        report, continued, events = self._resume_pointer(context, {"yegor_mtproto": critical})
        self.assertIn("account-critical pointer requires a new exact call", report["reason"])
        self.assertFalse(report["lease_acquired"])
        self.assertEqual(continued, {})
        self.assertEqual(events, [])
        critical.assert_not_called()

    def test_pointer_refusals_are_inert_across_restart(self):
        cases = (("fs_read", "[", "describe(fs_read)"),
                 ("fs_write", "{}", "в этом ходе нет"),
                 ("call", "{}", "в этом ходе нет"))
        for target, args, expected in cases:
            for started in (False, True):
                with self.subTest(target=target, started=started):
                    context = self._create(f"pointer-refusal-{target}-{started}")
                    catalog = [{"name": "fs_read"}]
                    self._pointer(context, target, args, catalog=catalog)
                    if started:
                        self.manager.start_tool(
                            context.run_id, "pointer", "call", {"name": target, "args_json": args},
                            side_effect=False,
                        )
                    self._pause(context)
                    forbidden = mock.Mock(side_effect=AssertionError("refused pointer entered a hand"))
                    report, continued, events = self._resume_pointer(
                        context, {"call": forbidden, "fs_read": forbidden, "fs_write": forbidden},
                    )
                    self.assertEqual(report["status"], "completed", report)
                    forbidden.assert_not_called()
                    self.assertEqual([row["kind"] for row in events], ["tool_started", "tool_result"])
                    self.assertIs(events[0]["side_effect"], False)
                    self.assertEqual(events[1]["metadata"]["outcome"], "refused")
                    self.assertIn(expected, continued["messages"][-1]["content"][0]["content"])

    def test_wrapped_review_reuses_completed_receipt_and_blocks_unsettled_replay(self):
        args = {"task_id": "code-fixture", "action": "status", "review_id": None}
        for state in ("pending", "outstanding", "completed"):
            with self.subTest(state=state):
                context = self._create(f"pointer-review-{state}")
                self._pointer(context, "coding_review", args)
                if state != "pending":
                    self.manager.start_tool(
                        context.run_id, "pointer", "coding_review",
                        {"task_id": "code-fixture", "action": "status"}, side_effect=False,
                    )
                if state == "completed":
                    ref = self.manager.store_result(context.run_id, "review receipt",
                                                    call_id="pointer", name="coding_review")
                self._pause(context)
                review = mock.Mock()
                report, continued, _ = self._resume_pointer(context, {"coding_review": review})
                review.assert_not_called()
                if state == "completed":
                    self.assertEqual(report["status"], "completed", report)
                    self.assertIn(ref["result_id"], continued["messages"][-1]["content"][0]["content"])
                else:
                    self.assertEqual(report["plan_kind"], "blocked", report)
                    self.assertIn("unsettled wrapped coding_review", report["reason"])
                    self.assertFalse(report["lease_acquired"])

    def test_desktop_operation_id_never_authorizes_effect_replay(self):
        context = self._create("desktop-no-replay")
        call_input = {
            "action": "click", "x": 20, "y": 30,
            "operation_id": "model-supplied-not-a-ledger",
        }
        block = {
            "type": "tool_use", "id": "desktop-one", "name": "computer",
            "input": call_input,
        }
        self._model(context, blocks=[block], stop_reason="tool_use", text="")
        self.assertTrue(agent._tool_has_side_effect("computer", call_input))
        self.assertEqual(
            agent._tool_idempotency_key(
                context, "desktop-one", "computer", call_input,
            ),
            "",
        )
        self.manager.start_tool(
            context.run_id, "desktop-one", "computer", call_input,
            side_effect=True,
        )
        self._pause(context)

        with mock.patch.dict(agent.TOOL_IMPL, {
            "computer": mock.Mock(
                side_effect=AssertionError("desktop effect was replayed"),
            ),
        }), mock.patch.object(
            agent, "_model_call", side_effect=AssertionError("model was called"),
        ):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "in_doubt")
        self.assertEqual(report["status"], "noop")
        self.assertFalse(report["lease_acquired"])

    def test_direct_outbox_acceptance_wakes_exact_continuation_without_resend(self):
        context = self._create("direct-outbox")
        block = {
            "type": "tool_use", "id": "send-one", "name": "send_message",
            "input": {"to": "42", "text": "ping"},
        }
        self._model(context, blocks=[block], stop_reason="tool_use", text="")
        key = f"telegram-outbox:{context.run_id}:tool:send-one"
        self.manager.start_tool(
            context.run_id, "send-one", "send_message",
            {"to": "42", "text": "ping"}, side_effect=True,
            idempotency_key=key,
        )
        self._pause(
            context,
            reason="durable send_message intent awaits Telegram acceptance",
        )
        random_id = telegram_outbox.stable_random_id(key)
        entry = {
            "state": "accepted", "key": key, "kind": "text",
            "run_id": context.run_id, "call_id": "send-one",
            "purpose": "tool:send_message", "peer_id": 42,
            "topic_id": None, "random_id": random_id,
            "payload": {"text": "ping"},
            "receipt": {"message_id": 501, "random_id": random_id},
        }
        agent.run_direct_outbox_prepared(entry, target_label="peer 42")
        with mock.patch.dict(agent._TELETHON, {
            "project_direct_outbox_acceptance": lambda _proof, _entry: "ok",
        }):
            self.assertTrue(agent.run_direct_outbox_accepted(entry))
        continued = {}

        def terminal(**kwargs):
            continued.update(kwargs)
            return "accepted and continued"

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(agent, "_terminal_tool_loop", side_effect=terminal), \
                mock.patch.dict(agent.TOOL_IMPL, {
                    "send_message": mock.Mock(
                        side_effect=AssertionError("accepted send was replayed"),
                    ),
                }):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "replay_model_tool_response")
        self.assertTrue(report["lease_acquired"])
        send_result = continued["messages"][-1]["content"][0]["content"]
        self.assertIn("ResultRef", send_result)
        self.assertEqual(self.manager.manifest(context.run_id)["status"], "running")
        self.assertTrue(any(
            row.get("tool") == "telegram.deliver"
            for row in self.manager.events(context.run_id)
        ))

    def test_direct_projection_retries_after_crash_without_duplicate_effect(self):
        context = self._create("projection-crash")
        block = {
            "type": "tool_use", "id": "send-one", "name": "send_message",
            "input": {"to": "42", "text": "ping"},
        }
        self._model(context, blocks=[block], stop_reason="tool_use", text="")
        key = f"telegram-outbox:{context.run_id}:tool:send-one"
        self.manager.start_tool(
            context.run_id, "send-one", "send_message",
            {"to": "42", "text": "ping"}, side_effect=True,
            idempotency_key=key,
        )
        self._pause(
            context,
            reason="durable send_message intent awaits Telegram acceptance",
        )
        random_id = telegram_outbox.stable_random_id(key)
        entry = {
            "state": "accepted", "key": key, "kind": "text",
            "run_id": context.run_id, "call_id": "send-one",
            "purpose": "tool:send_message", "peer_id": 42,
            "topic_id": None, "reply_to": None, "random_id": random_id,
            "payload": {"text": "ping"},
            "receipt": {"message_id": 503, "random_id": random_id},
        }
        agent.run_direct_outbox_prepared(entry, target_label="peer 42")
        callback_calls = []
        projected_keys = set()
        visible_effects = []

        def projector(proof, _entry):
            callback_calls.append(proof["entry"]["key"])
            if proof["entry"]["key"] not in projected_keys:
                projected_keys.add(proof["entry"]["key"])
                visible_effects.append(proof["entry"]["key"])
            return "projected"

        original_store = self.manager.store_result
        fail_once = {"value": True}

        def flaky_store(*args, **kwargs):
            if (kwargs.get("name") == "telegram-outbox-projection"
                    and fail_once["value"]):
                fail_once["value"] = False
                raise RuntimeError("crash after social projection")
            return original_store(*args, **kwargs)

        with mock.patch.dict(agent._TELETHON, {
            "project_direct_outbox_acceptance": projector,
        }), mock.patch.object(self.manager, "store_result", side_effect=flaky_store):
            with self.assertRaisesRegex(RuntimeError, "crash after social projection"):
                agent.run_direct_outbox_accepted(entry)
            self.assertTrue(agent.run_direct_outbox_accepted(entry))

        self.assertEqual(callback_calls, [key, key])
        self.assertEqual(visible_effects, [key])
        self.assertEqual(len([
            row for row in self.manager.events(context.run_id)
            if row.get("kind") == "direct_outbox_projection"
        ]), 1)
        self.assertEqual(len([
            row for row in self.manager.events(context.run_id)
            if row.get("kind") == "tool_result"
            and row.get("call_id") == "send-one"
            and row.get("name") == "send_message"
        ]), 1)

    def test_completed_implicit_file_restores_atomic_stage_before_checkpoint(self):
        context = self._create("staged-file-gap")
        source = self.base / "report.txt"
        source.write_text("durable report", encoding="utf-8")
        call_input = {"path": str(source), "caption": "ready"}
        block = {
            "type": "tool_use", "id": "file-one", "name": "send_file",
            "input": {**call_input, "to": None},
        }
        self._model(context, blocks=[block], stop_reason="tool_use", text="")
        channel, _snapshot = agent._load_exact_run_channel(self.manager, context)
        outbound: list[media.OutboundMedia] = []
        direct_calls = []
        channel_token = agent._TURN_CHANNEL.set(channel)
        outbound_token = agent._TURN_OUTBOUND.set(outbound)
        guard_token = agent._TURN_MEDIA_GUARD.set({})
        run_token = run_context.set_run(context)
        key = agent._tool_idempotency_key(context, "file-one", "send_file", call_input)
        self.assertEqual(key, f"turn-media-stage:{context.run_id}:tool:file-one")
        self.manager.start_tool(
            context.run_id, "file-one", "send_file", call_input,
            side_effect=True, idempotency_key=key,
        )
        execution_token = agent._TOOL_EXECUTION.set({
            "run_id": context.run_id, "call_id": "file-one", "tool": "send_file",
            "args": call_input, "side_effect": True, "idempotency_key": key,
        })
        before = agent._tool_outbound_snapshot()
        try:
            with mock.patch.object(workshop, "_resolve_read", return_value=source), \
                    mock.patch.dict(agent._TELETHON, {
                        "send_file": lambda *args: direct_calls.append(args) or "direct",
                    }):
                result = workshop.send_file(**call_input)
            self.assertIn("document", result)
            metadata = agent._tool_result_metadata(before)
            self.manager.store_result(
                context.run_id, result, call_id="file-one", name="send_file",
                idempotent=True, metadata=metadata,
            )
        finally:
            agent._TOOL_EXECUTION.reset(execution_token)
            run_context.reset_run(run_token)
            agent._TURN_MEDIA_GUARD.reset(guard_token)
            agent._TURN_OUTBOUND.reset(outbound_token)
            agent._TURN_CHANNEL.reset(channel_token)
        self.assertEqual(direct_calls, [])
        self.assertEqual(len(outbound), 1)
        staged = outbound[0]
        self._pause(context)

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(
                    agent, "_terminal_tool_loop", return_value="file ready",
                ), \
                mock.patch.object(
                    self.spool, "enqueue", side_effect=RuntimeError("handoff crash"),
                ), \
                mock.patch.dict(agent.TOOL_IMPL, {
                    "send_file": mock.Mock(
                        side_effect=AssertionError("completed stage was replayed"),
                    ),
                }):
            first = agent.resume_durable_run(context.run_id)

        self.assertEqual(first["plan_kind"], "replay_model_tool_response")
        self.assertTrue(first["lease_acquired"])
        self.assertEqual(first["status"], "failed")
        self.assertEqual(
            len([row for row in self.manager.events(context.run_id)
                 if row.get("call_id") == "file-one"
                 and row.get("kind") == "tool_result"]),
            1,
        )
        with mock.patch.object(
                agent, "_model_call", side_effect=AssertionError("model reauthored")):
            second = agent.resume_durable_run(context.run_id)
        self.assertEqual(second["plan_kind"], "transport_owned")
        self.assertTrue(second["transport_claimed"])
        pending = self.spool.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].queue_id, staged.queue_id)
        self.assertEqual(pending[0].path, staged.path)
        self.assertEqual(pending[0].sha256, staged.sha256)

    def test_owner_pause_after_direct_receipt_never_acquires_resume_lease(self):
        context = self._create("direct-owner-pause")
        block = {
            "type": "tool_use", "id": "send-one", "name": "send_message",
            "input": {"to": "42", "text": "ping"},
        }
        self._model(context, blocks=[block], stop_reason="tool_use", text="")
        key = f"telegram-outbox:{context.run_id}:tool:send-one"
        self.manager.start_tool(
            context.run_id, "send-one", "send_message",
            {"to": "42", "text": "ping"}, side_effect=True,
            idempotency_key=key,
        )
        self._pause(
            context,
            reason="durable send_message intent awaits Telegram acceptance",
        )
        self.manager.request_pause(
            context.run_id, actor="telegram:100", reason="leave it paused",
        )
        random_id = telegram_outbox.stable_random_id(key)
        entry = {
            "state": "accepted", "key": key, "kind": "text",
            "run_id": context.run_id, "call_id": "send-one",
            "purpose": "tool:send_message", "peer_id": 42,
            "topic_id": None, "random_id": random_id,
            "payload": {"text": "ping"},
            "receipt": {"message_id": 502, "random_id": random_id},
        }
        agent.run_direct_outbox_prepared(entry, target_label="peer 42")
        with mock.patch.dict(agent._TELETHON, {
            "project_direct_outbox_acceptance": lambda _proof, _entry: "ok",
        }):
            self.assertTrue(agent.run_direct_outbox_accepted(entry))

        with mock.patch.object(
                agent, "_model_call", side_effect=AssertionError("model called")):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["plan_kind"], "blocked")
        self.assertFalse(report["lease_acquired"])
        manifest = self.manager.manifest(context.run_id)
        self.assertEqual(manifest["status"], "paused")
        self.assertEqual(manifest["control"]["action"], "pause")
        self.assertFalse(any(
            row.get("control_action") == "resume_claim"
            for row in self.manager.events(context.run_id)
        ))

    def test_stale_human_owner_fails_before_lease_but_praxis_self_continues(self):
        human = self._create("stale-owner")
        self._model(
            human, blocks=[{"type": "text", "text": "human answer"}],
            stop_reason="end_turn", text="human answer",
        )
        self._pause(human)
        with mock.patch.object(agent.social, "owner_id", return_value="999"), \
                mock.patch.object(
                    agent, "guard_outbound_reply",
                    side_effect=AssertionError("stale owner reached guard"),
                ):
            rejected = agent.resume_durable_run(human.run_id)
        self.assertEqual(rejected["status"], "invalid_context")
        self.assertFalse(rejected["lease_acquired"])
        self.assertEqual(self.manager.manifest(human.run_id)["status"], "paused")
        self.assertFalse(any(
            row.get("control_action") == "resume_claim"
            for row in self.manager.events(human.run_id)
        ))

        self_channel = agent.ChannelContext(
            chat_id="100", room_id="100",
            principal_id=agent.PRAXIS_SELF_PRINCIPAL,
            is_dm=True, owner=False, known=True, _scope_override="owner",
        )
        praxis = self._create("praxis-self", channel=self_channel)
        self._model(
            praxis, blocks=[{"type": "text", "text": "self answer"}],
            stop_reason="end_turn", text="self answer",
        )
        self._pause(praxis)
        with mock.patch.object(agent.social, "owner_id", return_value="999"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            accepted = agent.resume_durable_run(praxis.run_id)
        self.assertEqual(accepted["status"], "completed")
        self.assertTrue(accepted["lease_acquired"])

    def test_stale_family_and_known_membership_fail_before_lease(self):
        cases = (
            (
                "family", agent.ChannelContext(
                    chat_id="200", room_id="200", principal_id="200",
                    is_dm=True, owner=False, known=True, family=True,
                ),
            ),
            (
                "known", agent.ChannelContext(
                    chat_id="300", room_id="300", principal_id="300",
                    is_dm=True, owner=False, known=True, family=False,
                ),
            ),
        )
        for suffix, channel in cases:
            with self.subTest(scope=suffix):
                context = self._create(f"stale-{suffix}", channel=channel)
                self._model(
                    context, blocks=[{"type": "text", "text": "never"}],
                    stop_reason="end_turn", text="never",
                )
                self._pause(context)
                with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                        mock.patch.object(agent.social, "is_family", return_value=False), \
                        mock.patch.object(agent.social, "category", return_value="unknown"), \
                        mock.patch.object(
                            agent, "_model_call",
                            side_effect=AssertionError("stale contact called model"),
                        ):
                    report = agent.resume_durable_run(context.run_id)

                self.assertEqual(report["status"], "invalid_context")
                self.assertFalse(report["lease_acquired"])
                self.assertEqual(
                    self.manager.manifest(context.run_id)["status"], "paused",
                )
                self.assertFalse(any(
                    row.get("control_action") == "resume_claim"
                    for row in self.manager.events(context.run_id)
                ))

    def test_missing_authority_snapshot_cannot_borrow_process_globals(self):
        context = self._create("missing-authority")
        self._model(
            context, blocks=[{"type": "text", "text": "never"}],
            stop_reason="end_turn", text="never",
        )
        self._pause(context)
        (self.manager.path(context.run_id) / "context.md").write_text(
            "# legacy context without immutable authority\n", encoding="utf-8",
        )
        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(agent, "_CURRENT_SCOPE", "owner"), \
                mock.patch.object(agent, "_CURRENT_CHAT", "100"), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("model called"),
                ):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["status"], "invalid_context")
        self.assertFalse(report["lease_acquired"])
        self.assertIn("context", report["reason"])
        self.assertIn("bytes changed", report["reason"])

    def test_valid_authority_rewrite_is_rejected_by_context_digest(self):
        context = self._create("valid-authority-tamper")
        self._model(
            context, blocks=[{"type": "text", "text": "never"}],
            stop_reason="end_turn", text="never",
        )
        self._pause(context)
        path = self.manager.path(context.run_id) / "context.md"
        original = path.read_text(encoding="utf-8")
        self.assertIn('"title": null', original)
        path.write_text(
            original.replace('"title": null', '"title": "forged"', 1),
            encoding="utf-8",
        )

        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("model called"),
                ):
            report = agent.resume_durable_run(context.run_id)

        self.assertEqual(report["status"], "invalid_context")
        self.assertFalse(report["lease_acquired"])
        self.assertIn("context bytes changed", report["reason"])
        self.assertFalse(any(
            row.get("control_action") == "resume_claim"
            for row in self.manager.events(context.run_id)
        ))

    def test_transport_owned_reconciliation_never_acquires_lease_or_model(self):
        context = self._create("transport-owned")
        self._model(
            context, blocks=[{"type": "text", "text": "send once"}],
            stop_reason="end_turn", text="send once",
        )
        self._pause(context)
        with mock.patch.object(agent.social, "owner_id", return_value="100"), \
                mock.patch.object(
                    agent, "guard_outbound_reply", side_effect=self._guard_passthrough,
                ), \
                mock.patch.object(
                    agent, "_model_call", side_effect=AssertionError("voice model called"),
                ):
            authored = agent.resume_durable_run(context.run_id)
        self.assertEqual(authored["status"], "completed")
        self.manager.recover()
        resume_claims_before = sum(
            row.get("control_action") == "resume_claim"
            for row in self.manager.events(context.run_id)
        )

        with mock.patch.object(
                agent, "_model_call", side_effect=AssertionError("transport called model")):
            transport = agent.resume_durable_run(context.run_id)

        self.assertEqual(transport["plan_kind"], "transport_owned")
        self.assertEqual(transport["status"], "noop")
        self.assertFalse(transport["lease_acquired"])
        self.assertEqual(
            sum(row.get("control_action") == "resume_claim"
                for row in self.manager.events(context.run_id)),
            resume_claims_before,
        )

    def test_resume_scan_reaches_effectful_run_beyond_permanent_noops(self):
        blocked_ids = []
        for index in range(25):
            context = self._create(f"starved-blocked-{index}")
            self._pause(context)
            blocked_ids.append(context.run_id)
        tail = self._create("starved-effectful")
        self._pause(tail)
        seen = []

        def resume_one(run_id):
            seen.append(run_id)
            if run_id == tail.run_id:
                return {
                    "run_id": run_id, "plan_kind": "continue_checkpoint",
                    "status": "completed", "lease_acquired": True,
                    "effects_started": True,
                }
            return {
                "run_id": run_id, "plan_kind": "blocked", "status": "noop",
                "lease_acquired": False, "effects_started": False,
            }

        with mock.patch.object(agent, "resume_durable_run", side_effect=resume_one):
            reports = agent.resume_durable_runs(limit=1)

        self.assertEqual(set(seen), set(blocked_ids + [tail.run_id]))
        self.assertEqual(len(seen), len(blocked_ids) + 1)
        self.assertEqual(seen[-1], tail.run_id)
        self.assertTrue(any(row.get("run_id") == tail.run_id for row in reports))


if __name__ == "__main__":
    unittest.main(verbosity=2)
