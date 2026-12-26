"""Offline regressions. Two unrelated rooms intentionally share message 51."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import mtproto_runner as runner
import run_manager
import test_addressed_active_fifo as fifo
import test_reply_hand as h
import tool_text_en


def room(chat="-700__topic__8"):
    return agent.ChannelContext(
        chat_id=chat, room_id=chat.partition("__topic__")[0],
        is_dm=False, principal_id=41, addressed=True, origin_message_id=51,
        address_message_id=51, address_kind="mention", origin_text="question",
        title="test", reply_targets=((50, "Alice", "first"), (51, "Bob", "second")))


class Address(unittest.TestCase):
    def test_anchor_and_map_are_bound_to_the_current_place(self):
        with h._lever():
            data = agent._presence_evidence(room())
            self.assertIn("telegram_reply_refs", data)
            self.assertIn("-700#topic:8/50", data)
            self.assertIn("-700#topic:8/51", data)
            self.assertNotIn("-701", data)
        with h._lever("off"):
            self.assertNotIn("telegram_reply_refs", agent._presence_evidence(room()))

    def test_schema_and_english_translation(self):
        with h._lever("on", PRAXIS_TOOLS_EN="off"):
            tool = next(x for x in agent.catalog_tools_for(room()) if x["name"] == "reply")
            self.assertEqual(tool_text_en.sha8(tool["description"]), tool_text_en.BASE_SHA["reply"])
            self.assertIn("telegram_reply_refs", tool["description"])
        with h._lever("on", PRAXIS_TOOLS_EN="on"):
            en = next(x for x in agent.catalog_tools_for(room()) if x["name"] == "reply")
            self.assertIn("telegram_reply_refs", en["input_schema"]["properties"]["reply_to"]["description"])

    def test_dm_numbers_are_compatible_and_matrix_is_opaque(self):
        dm = replace(h._owner_dm(), origin_message_id=51)
        self.assertEqual(agent._reply_parent(dm, "#51"), "#51")
        self.assertEqual(agent._reply_parent(dm, "52"), "52")
        self.assertIsNone(agent._reply_parent(dm, "102/51"))
        self.assertEqual(agent._reply_parent(replace(dm, chat_id="matrix:!a:b"), "$event"), "$event")
        self.assertIsNone(agent._reply_parent(replace(room(), room_id="-701"), "-700#topic:8/51"))

    def test_address_works_independently_of_when_the_message_was_presented(self):
        inbox = fifo.ActiveAddressedFIFO()
        inbox.setUp()
        self.addCleanup(inbox.doCleanups)
        tok = agent._TURN_ADDRESSED_INBOUND.set(inbox.inbox)
        self.addCleanup(agent._TURN_ADDRESSED_INBOUND.reset, tok)
        with h._lever():
            inbox.incoming(55, "late")
            content = inbox.inbox.take()
            self.assertIn("reply_to=-700#topic:8/55", content)
            self.assertEqual(agent._reply_parent(room(), "-700#topic:8/55"), "55")
            inbox.inbox.presented()
            self.assertEqual(agent._reply_parent(room(), "-700#topic:8/55"), "55")
            self.assertIsNone(agent._reply_parent(room("-700__topic__7"), "-700#topic:8/55"))
            self.assertIsNone(agent._reply_parent(room("-701"), "-700#topic:8/55"))

    def test_read_another_room_does_not_install_its_ids(self):
        current = room()
        token = agent._TURN_CHANNEL.set(current)
        self.addCleanup(agent._TURN_CHANNEL.reset, token)
        with h._lever(), patch.dict(agent._TELETHON, {
                "read_other_chat": lambda peer, limit: "other room #51 and #71928",
                "transport_state": lambda: {"connected": True}}), patch.object(
                agent, "guard_outbound_reply", side_effect=AssertionError("address before guard")) as guard:
            self.assertIn("71928", agent.tool_read_chat("-701"))
            self.assertIs(agent._TURN_CHANNEL.get(), current)
            for parent in ("71928", "-701/51", "-701/71928"):
                self.assertIn("Адрес сообщения не подтверждён", agent.tool_reply("ответ", parent))
            guard.assert_not_called()

    def test_resume_uses_immutable_room_not_the_last_dm_or_another_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = run_manager.RunManager(Path(tmp))
            with patch.object(agent, "_RUN_MANAGER", manager), h._lever():
                created = agent._create_durable_run(
                    ctx=room(), kind="chat_turn", goal="room A", conversation="A")
                other = agent._create_durable_run(
                    ctx=replace(h._owner_dm(), origin_message_id=51),
                    kind="chat_turn", goal="room B", conversation="B")
                b, _ = agent._load_exact_run_channel(manager, other)
                a, _ = agent._load_exact_run_channel(manager, created)
                self.assertEqual(agent._reply_parent(b, "101/51"), "51")
                self.assertIsNone(agent._reply_parent(a, "101/51"))
                self.assertIsNone(agent._reply_parent(a, "-700#topic:9/51"))
                self.assertEqual(agent._reply_parent(a, "-700#topic:8/51"), "51")


class Wire(unittest.TestCase):
    setUp = h.TheWholeWayDownToTheQueue.setUp

    def reply(self, *parents, ctx=None, peer=-700, forum=True):
        channel = ctx or room()
        model = h._Model(*(h._calls_reply("step-" + str(i), "Отчёт готов.", reply_to=p)
                           for i, p in enumerate(parents)), h._says("done"))
        async def resolve(ref):
            return SimpleNamespace(id=peer, title="test", forum=forum)
        with h._lever(), patch.object(agent, "_model_call", model), \
                patch.object(agent, "guard_outbound_reply", side_effect=lambda draft, *a, **kw: draft), \
                patch.object(runner, "_resolve_entity", resolve), \
                patch.object(runner, "_marked_peer_id", return_value=peer):
            agent.voice_turn_envelope(channel.chat_id, "question", "Bob", ctx=channel)

    def test_foreign_bare_and_malformed_ids_do_not_fall_back_to_root(self):
        self.reply("71928", "51", "#51", "-701#topic:8/51", "-700#topic:9/51",
                   "-700/51", "-700#topic:8/0", "-700#topic:8/2147483648", "bad")
        self.assertEqual(self.wire, [])

    def test_refusal_then_exact_correction_same_text_once_and_durable_receipt(self):
        self.reply("71928", "-700#topic:8/51")
        self.assertEqual([x["reply_to"] for x in self.wire], [51])
        row = runner._direct_outbox().get(self.wire[0]["key"])
        self.assertEqual((str(row["peer_id"]), row["topic_id"], row["reply_to"]), ("-700", 8, 51))
        self.assertEqual(row["state"], "accepted")
        receipt = runner._direct_outbox_result(row)
        self.assertIn("requested_reply_to=-700#topic:8/51", receipt)
        self.assertIn("message_id=901", receipt)
        self.assertEqual(runner._direct_outbox_result(row), receipt)
        self.assertEqual(len(self.wire), 1)

    def test_interleaved_owner_and_resume_use_own_channels_and_existing_receipts(self):
        async def resolve(ref):
            return SimpleNamespace(id=int(ref), title="test", forum=(str(ref) == "-700"))

        def start(ctx):
            return agent._create_durable_run(ctx=ctx, kind="chat_turn", goal="test",
                                             conversation="question")

        def resume(ctx, call_id, text, parent):
            manifest = agent._runs().manifest(ctx.run_id)
            plan = agent.run_resume.ResumePlan(
                run_id=ctx.run_id, kind="continue_checkpoint", status="running", reason="fixture",
                revision=manifest["revision"], event_seq=manifest["event_seq"], context=ctx)
            runtime = agent._AgentResumeRuntime(plan)
            return runtime._execute_tool(call_id=call_id, name="reply",
                                         call_input=dict(text=text, reply_to=parent))["content"]

        with h._lever(), patch.object(agent.social, "owner_id", return_value=101), \
                patch.object(agent, "guard_outbound_reply", side_effect=lambda draft, *a, **kw: draft), \
                patch.object(runner, "_resolve_entity", resolve), \
                patch.object(runner, "_marked_peer_id", side_effect=lambda ent: ent.id):
            archive = runner.group_context
            groups = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
            self.stack.enter_context(patch.object(archive, "GROUPS_DIR", groups))
            self.stack.enter_context(patch.object(runner, "_group_archive_enabled", return_value=True))
            self.stack.enter_context(patch.object(runner, "_self_id", 909))
            pushed = self.stack.enter_context(patch.object(runner, "_buf_push", wraps=runner._buf_push))
            noted = self.stack.enter_context(patch.object(agent.notes, "append", wraps=agent.notes.append))
            a = start(replace(room(), known=False))
            b = start(replace(h._owner_dm(), origin_message_id=51))
            self.assertIn("message_id=901", resume(b, "b", "Ответ владельцу.", "101/51"))
            self.assertIn("Не отправила", resume(a, "foreign", "Ответ группе.", "101/51"))
            self.assertIn("message_id=902", resume(a, "a", "Ответ группе.", "-700#topic:8/51"))
            self.assertEqual(len(self.wire), 2)
            for row, current, peer, topic, call_id in zip(
                    self.wire, [b, a], [101, -700], [None, 8], ["b", "a"]):
                self.assertEqual(row["key"], f"telegram-outbox:{current.run_id}:tool:{call_id}")
                accepted = runner._direct_outbox().get(row["key"])
                self.assertEqual((int(accepted["peer_id"]), accepted["topic_id"], accepted["reply_to"]),
                                 (peer, topic, 51))
                replayed = asyncio.run_coroutine_threadsafe(
                    runner._send_direct_outbox_entry(dict(accepted)), self.loop).result(10)
                self.assertEqual(replayed["receipt"], accepted["receipt"])
            self.assertEqual(len(self.wire), 2)
            for recorded in (pushed, noted):
                self.assertEqual([call.args[0] for call in recorded.call_args_list],
                                 ["101", "-700__topic__8"])
            lines = archive.archive_path("-700").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            out = json.loads(lines[0])
            self.assertEqual((str(out["peer_id"]), out["topic_id"], out["message_id"],
                              out["reply_to_message_id"], out["outgoing"]),
                             ("-700", 8, 902, 51, True))

    def test_old_quote_outside_turn_and_archive_is_allowed(self):
        self.reply("-700#topic:8/44", ctx=replace(room(), reply_targets=()))
        self.assertEqual([x["reply_to"] for x in self.wire], [44])

    def test_old_quote_in_ordinary_chat_without_any_current_targets(self):
        self.reply("-700/45", forum=False, ctx=replace(room("-700"), reply_targets=(),
                   address_message_id=None, origin_message_id=None))
        self.assertEqual([x["reply_to"] for x in self.wire], [45])

    def test_same_selector_cannot_hide_a_different_archived_topic(self):
        archive = runner.group_context
        groups = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(archive, "GROUPS_DIR", groups))
        for mid, topic in [(43, 9), (44, 8)]:
            archive.observe_message(peer_id="-700", topic_id=topic, message_id=mid,
                                    sender_id=32, sender_name="test", timestamp=1700000000,
                                    text="old", reply_to_message_id=None)
        self.reply("-700#topic:8/43", "-700#topic:8/44")
        self.assertEqual([x["reply_to"] for x in self.wire], [44])
        self.assertTrue(self.wire[0]["key"].endswith(":step-1"))

    def test_legacy_archive_branch_keeps_the_verified_topic(self):
        archive = runner.group_context
        groups = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.object(archive, "GROUPS_DIR", groups))
        tr = runner.telegram_routes
        self.stack.enter_context(patch.object(tr, "DIR", groups / "routes"))
        tr.observe("-700", kind="get_forum_topics_ok", message_id=5)
        tr.observe_branches("-700", {10: 8})
        archive.observe_message(peer_id="-700", topic_id=10, message_id=46,
                                sender_id=32, sender_name="test", timestamp=1700000000,
                                text="old", reply_to_message_id=None)
        self.reply("-700#topic:8/46")
        self.assertEqual([x["reply_to"] for x in self.wire], [46])

    def test_plain_reply_stays_in_topic(self):
        self.reply("")
        self.assertEqual([x["reply_to"] for x in self.wire], [8])

    def test_ordinary_group_supports_real_quote(self):
        self.reply("-700/51", ctx=room("-700"), forum=False)
        self.assertEqual([x["reply_to"] for x in self.wire], [51])

    def test_peer_resolution_disagrees(self):
        self.reply("", peer=-701)
        self.assertEqual(self.wire, [])

    def test_stale_topic_in_ordinary_group_is_refused(self):
        self.reply("", forum=False)
        self.assertEqual(self.wire, [])

    def direct(self, entity, status, existing=None):
        async def resolve(ref):
            return entity
        registry = self.stack.enter_context(tempfile.TemporaryDirectory())
        tr = runner.telegram_routes
        with patch.object(tr, "DIR", Path(registry)):
            if status == tr.FALSE:
                tr.observe("-700", kind="channel_forum_missing", message_id=1500)
            elif status == tr.TRUE:
                tr.observe("-700", kind="get_forum_topics_ok", message_id=1500)
            self.assertEqual(tr.status_at(-700)[0], status)
        execution = dict(tool="send_message", run_id="run-a", call_id="send-a")
        with patch.object(runner, "_direct_tool_execution", return_value=execution), \
                patch.object(runner, "_resolve_entity", resolve), \
                patch.object(runner, "_frozen_refusal", return_value=""), \
                patch.object(runner, "_marked_peer_id", return_value=-700), \
                patch.object(runner.telegram_routes, "DIR", Path(registry)), \
                patch.object(runner.telegram_followups.LEDGER, "recent_same_text", return_value=None), \
                patch.object(runner.social_pulse, "allow_outbound", return_value=(True, "")), \
                patch.object(runner, "_direct_outbox") as provider:
            outbox = provider.return_value
            outbox.get.return_value = existing
            outbox.prepare_text.side_effect = StopBeforeEnqueue()
            return runner._sync_send_message("-700__topic__726", "report")

    def test_known_nonforum_direct_send_refused_before_enqueue(self):
        for ent in (SimpleNamespace(id=700, title="A"),
                    SimpleNamespace(id=700, title="A", forum=True, min=True)):
            result = self.direct(ent, runner.telegram_routes.FALSE)
            self.assertIsInstance(result, agent.DirectSendRefusal)
            self.assertIn("без тем", result)
        self.assertEqual(self.wire, [])

    def test_forum_unknown_and_existing_intent_preserve_old_path(self):
        ordinary = SimpleNamespace(id=700, title="A", forum=False)
        forum = SimpleNamespace(id=700, title="A", forum=True)
        unknown = SimpleNamespace(id=700, title="A")
        for entity, status, old in [(ordinary, "false", {"state": "accepted"}),
                                    (forum, "false", None), (unknown, "unknown", None),
                                    (unknown, "true", None)]:
            with self.assertRaises(StopBeforeEnqueue):
                self.direct(entity, status, old)


class StopBeforeEnqueue(Exception):
    """No transport, even on the unpatched control."""
