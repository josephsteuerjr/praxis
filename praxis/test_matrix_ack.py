"""A successful fresh Matrix reply closes its own run exactly once."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import matrix_adapter as matrix
import media
import run_context
import run_manager
from test_matrix_adapter import CHAT, ROOM, TIM, FakeApi, config, event, Mind


class FreshMatrixReceipt(unittest.IsolatedAsyncioTestCase):
    async def drive(self, situation):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = run_manager.RunManager(root)
            rid = "run-matrix-bound"
            api = FakeApi()
            calls = []
            def voice(chat, conversation, **kw):
                calls.append(chat)
                ctx = kw["ctx"]
                context = run_context.RunContext.create(
                    run_id=rid, kind="chat_turn", goal="test", principal_id="unknown", scope=ctx.scope,
                    origin_chat_id=CHAT, delivery_chat_id=CHAT if situation != "other" else "100",
                    model_profile="voice")
                mgr.create(context, conversation)
                mgr.transition(rid, "running", expected="pending")
                kw["on_run"](rid)
                for cid in ("one", "two"):
                    # The Matrix hand verifies the journaled intent before PUT.
                    args = {"text": "ordinary", "reply_to": "$in-1"}
                    key = agent._tool_idempotency_key(context, cid, "reply", args)
                    mgr.start_tool(rid, cid, "reply", args, side_effect=True, idempotency_key=key)
                    with patch.object(agent, "current_tool_execution",
                                      return_value={"run_id": rid, "call_id": cid}):
                        val = service.reply_sync(chat, **args)
                    if situation != "missing" or cid == "one":
                        mgr.store_result(rid, str(val), call_id=cid, name="reply")
                if situation == "no_ref":
                    mgr.append_event(rid, "outbound_guard_input")
                else:
                    agent._store_outbound_guard_input(
                        rid, draft="", conversation=conversation, orient="", turn={}, tool_trace="",
                        grounding_images=(), outbound_context="", outbound_images=(),
                        repeat_discriminator="", outbound=(
                            [type("Item", (), {"queue_id": "left"})()] if situation == "media" else []))
                if situation == "sender":
                    service.store._state["inbound"]["$in-1"]["sender"] = "@wrong:example.org"
                if situation == "second":
                    service.store.bind_run("$in-2", rid)
                if situation in ("alias", "foreign", "bad_id", "numeric"):
                    row = list(service.store._state["outbound"].values())[1]
                    row["receipt"]["event_id"] = {
                        "alias": "$in-1", "foreign": "$other", "bad_id": "$bad id", "numeric": "123"
                    }[situation]
                if situation == "paused":
                    mgr.transition(rid, "paused", expected="running")
                if situation == "work":
                    mgr.start_tool(rid, "third", "shell", {}, side_effect=True)
                if situation in ("txn", "same", "receipt", "call"):
                    rows = list(service.store._state["outbound"].values())
                    if situation == "txn":
                        rows[1]["txn_id"] = "alien"
                    if situation == "same":
                        rows[1]["receipt"] = rows[0]["receipt"].copy()
                    if situation == "receipt":
                        rows[1]["receipt"] = {}
                    if situation == "call":
                        rows[1]["call_id"] = "alien"
                return media.TurnEnvelope(run_id="wrong" if situation == "unbound" else rid,
                                          deferred=situation == "deferred", failed=situation == "failed")
            service = matrix.MatrixService(config(root), mind=Mind(), api=api, voice=voice)
            service.loop = asyncio.get_running_loop()
            with patch.object(agent, "_RUN_MANAGER", mgr), patch.object(agent, "BASE", root), \
                 patch.object(agent, "run_delivery_completed", side_effect=AssertionError("telegram")):
                self.assertTrue(service.store.claim(event()))
                if situation == "recap":
                    with patch.object(mgr, "write_recap", side_effect=OSError("interrupted")):
                        await service._process(event())
                    self.assertEqual(mgr.manifest(rid)["status"], "done")
                    self.assertFalse((mgr.path(rid)/"RECAP.md").exists())
                    agent.recover_durable_state(run_ids=[rid])
                else:
                    await service._process(event())
                self.assertEqual(len(api.sent), 2, service.store.inbound("$in-1").get("error"))
                self.assertEqual([row["reply_to"] for row in api.sent], ["$in-1", "$in-1"])
                self.assertNotEqual(api.sent[0]["txn_id"], api.sent[1]["txn_id"])
                self.assertEqual(calls, [CHAT])
                status = mgr.manifest(rid)["status"]
                self.assertEqual(status, "done" if situation in ("ok", "recap") else
                                 "paused" if situation == "paused" else "running")
                if situation in ("ok", "recap"):
                    self.assertEqual(service.store.inbound("$in-1")["status"], "done")
                    self.assertFalse(service.store.claim(event()))
                    self.assertEqual(agent.reap_orphaned_cognitive_runs(), [])
                    self.assertEqual(mgr.manifest(rid)["status"], "done")
                    self.assertEqual(len(api.sent), 2)
                    recap = (mgr.path(rid)/"RECAP.md").read_text()
                    self.assertIn("Replies accepted by Matrix: 2", recap)
                    self.assertNotIn("No delivery receipt", recap)
                    self.assertNotIn("$event-1", recap)
                    self.assertFalse(any(row.get("tool") == "telegram.deliver"
                                         for row in mgr.events(rid, strict=True)))

    async def test_close_only_matching_fresh_terminal_reply(self):
        await self.drive("ok")

    async def test_failed_recap_write_is_repairable_without_resend(self):
        await self.drive("recap")

    async def test_forged_or_unbound_receipts(self):
        for situation in ("sender", "second", "alias", "foreign", "bad_id", "numeric", "no_ref", "media"):
            with self.subTest(situation=situation):
                await self.drive(situation)

    async def test_controls_incomplete_or_foreign_receipts_never_close(self):
        for situation in ("paused", "deferred", "failed", "work", "txn", "same",
                          "missing", "receipt", "call", "other", "unbound"):
            with self.subTest(situation=situation):
                await self.drive(situation)
