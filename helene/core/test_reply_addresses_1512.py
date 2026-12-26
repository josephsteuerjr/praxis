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
import test_reply_hand as h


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
        with h._lever():
            self.assertEqual(agent._reply_parent(room(), "-700#topic:8/55"), "55")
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
                self.assertIn("telegram_reply_refs", agent.tool_reply("ответ", parent))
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
