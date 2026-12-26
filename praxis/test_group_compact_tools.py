"""The ordinary group tools' scoped, durable model-facing boundary."""
from __future__ import annotations

import contextlib
from dataclasses import replace
import json
import os
import unittest
from unittest import mock

import agent
import tool_offerings
import tool_profile
import tool_text_en


GROUP = agent.ChannelContext(chat_id="-1001777", room_id="-1001777", is_dm=False)
TOPIC = replace(GROUP, chat_id="-1001777__topic__19", owner=True)
DM = agent.ChannelContext(chat_id="42", owner=True)
MATRIX = agent.ChannelContext(chat_id="matrix:room", is_dm=False)
NEW = {"compact_prepare", "compact_write"}


@contextlib.contextmanager
def channel(ctx):
    token = agent._TURN_CHANNEL.set(ctx)
    try:
        yield
    finally:
        agent._TURN_CHANNEL.reset(token)


def names(rows):
    return tool_offerings.local_function_names(rows)


class OrdinaryGroupCompactTools(unittest.TestCase):
    def test_native_even_with_legacy_pointer_roster_and_authored_profile(self):
        # An active ledger with no authored native additions tests the pin rather
        # than accidentally inheriting the fixture's full roster as preferences.
        ledger = tool_profile.Ledger(True, b"", (), {})
        with mock.patch.dict(os.environ, {"PRAXIS_TOOLS_POINTERS": "on",
                                         "PRAXIS_TOOL_PROFILE_OVERRIDE": "pointers"}), \
                mock.patch.object(agent, "NATIVE_HAND_NAMES", agent._NATIVE_CORE):
            for ctx in (GROUP, TOPIC):
                with self.subTest(ctx=ctx):
                    plan = agent._tool_offering_plan(ctx, ledger=ledger)
                    self.assertEqual(plan.profile["mode"], "pointers")
                    self.assertTrue(NEW <= set(plan.profile["pinned_names"]))
                    self.assertTrue(NEW <= names(agent.offered_tools_for(ctx, plan)))
                    self.assertTrue(NEW <= names(agent.offered_tools_for(ctx)))
                    self.assertNotIn("memory_compact", plan.profile["pointer_text"])
                    self.assertNotIn("memory_compact", agent._hands_contract_text(ctx))
                    with agent._bind_tool_catalog(ctx, plan=plan):
                        self.assertNotIn("memory_compact", agent._catalog_for_turn())
            for ctx in (DM, MATRIX, replace(TOPIC, unattended_mail=True)):
                with self.subTest(ctx=ctx):
                    self.assertFalse(NEW & names(agent.catalog_tools_for(ctx)))
            self.assertIn("memory_compact", names(agent.catalog_tools_for(DM)))
            self.assertNotIn("compact_prepare", agent._hands_contract_text(DM))

    def test_schema_both_languages_same_arguments_and_no_room_override(self):
        raw = [agent.COMPACT_PREPARE_TOOL, agent.COMPACT_WRITE_TOOL]
        with mock.patch.dict(os.environ, {"PRAXIS_TOOLS_EN": "on", "PRAXIS_TOOLS_POINTERS": "off"}):
            actual = {row.get("name"): row for row in agent.offered_tools_for(TOPIC)}
            self.assertNotIn("memory_compact", actual)
            self.assertEqual([actual[n] for n in ("compact_prepare", "compact_write")],
                             tool_text_en.apply(raw))
            for label, values in tool_text_en.coverage(raw).items():
                if label != "tools":
                    self.assertEqual(values, [], label)
        for tool, keys in zip(raw, [("from_id", "to_id"), ("snapshot", "text")]):
            self.assertEqual(tuple(tool["input_schema"]["properties"]), keys)
            self.assertEqual(tuple(tool["input_schema"]["required"]), keys)

    def test_tools_bind_current_native_topic_and_keep_complete_payload(self):
        original = {"ok": True, "snapshot": "source-proof", "previous": None,
                    "messages": [{"id": 7, "line": "виньетка\n" * 1200 + "конец"}],
                    "remaining": 19}
        saved = {"ok": True, "compact_id": "recap-proof", "folded": 1, "remaining": 19}
        with channel(TOPIC), mock.patch.object(agent.memory_life, "group_compact_prepare", return_value=original) as prepare, \
                mock.patch.object(agent.memory_life, "group_compact_write", return_value=saved) as write:
            output = agent.TOOL_IMPL["compact_prepare"](7, 7)
            self.assertEqual(json.loads(output), original)
            prepare.assert_called_once_with(TOPIC.chat_id, 7, 7)
            owner_text = "  первая строка\nвторая  "
            self.assertEqual(json.loads(agent.tool_compact_write("source-proof", owner_text))["reason"],
                             "prepare_read_required")
            write.assert_not_called()
            with agent._tool_scope({'_compact_read': True}):
                self.assertEqual(json.loads(agent.TOOL_IMPL["compact_write"]("source-proof", owner_text)), saved)
            write.assert_called_once_with(TOPIC.chat_id, "source-proof", owner_text)
            with mock.patch.object(agent.frame_epoch, 'max_chars', return_value=300):
                refusal = json.loads(agent.tool_compact_prepare(7, 7))
                self.assertEqual(refusal['reason'], 'range_too_large')
                self.assertNotIn('snapshot', refusal)
        budget = agent._tool_inline_chars("compact_prepare", output)
        ref = {"inline": agent.run_manager.RunManager._inline_text(output, budget)}
        self.assertEqual(json.loads(agent._result_for_model(ref).splitlines()[0]), original)
        self.assertFalse(ref["inline"]["truncated"])
        self.assertFalse(agent._tool_has_side_effect("compact_prepare", {}))
        self.assertTrue(agent._tool_has_side_effect("compact_write", {}))

    def test_read_proof_is_a_complete_preceding_prepare_result(self):
        request = dict(role='assistant', content=[dict(type='tool_use', name='compact_prepare', id='a')])
        result = dict(type='tool_result', tool_use_id='a', content=json.dumps(
            dict(snapshot='x', count=1, messages=[dict(line='body')], ok=True)))
        response = dict(role='user', content=[result])
        self.assertTrue(agent._compact_read([request, response], 'x'))
        self.assertFalse(agent._compact_read([request], 'x'))
        self.assertFalse(agent._compact_read([request, response], 'old'))
        for change in (dict(tool_use_id='b'), dict(content=result['content'][:-4])):
            self.assertFalse(agent._compact_read([request, dict(role='user', content=[dict(result, **change)])], 'x'))

    def test_scope_and_arguments_checked_before_storage(self):
        wrong_peer = replace(TOPIC, room_id="-1001888")
        outside = (None, DM, MATRIX, wrong_peer, replace(TOPIC, unattended_mail=True))
        with mock.patch.object(agent.memory_life, "group_compact_prepare") as prepare, \
                mock.patch.object(agent.memory_life, "group_compact_write") as write:
            for ctx in outside:
                with channel(ctx):
                    self.assertEqual(json.loads(agent.tool_compact_prepare(1, 2))["reason"],
                                     "ordinary_telegram_group_required")
                    self.assertEqual(json.loads(agent.tool_compact_write("token", "words"))["reason"],
                                     "ordinary_telegram_group_required")
            with channel(GROUP):
                for from_id, to_id in ((True, 3), (1, False), ("1", 3), (0, 3), (4, 3)):
                    self.assertEqual(json.loads(agent.tool_compact_prepare(from_id, to_id))["reason"],
                                     "invalid_message_bounds")
                self.assertEqual(json.loads(agent.tool_compact_write("token", "  "))["reason"],
                                 "snapshot_and_text_required")
            prepare.assert_not_called()
            write.assert_not_called()

    def test_group_state_does_not_even_consult_legacy_offer_store(self):
        with mock.patch.object(agent.memory_life, "fold_offers") as offers:
            state = agent.build_state_evidence_block(include_fold_offers=False)
        offers.assert_not_called()
        self.assertNotIn('"label":"fold_offers"', state)


if __name__ == "__main__":
    unittest.main()
