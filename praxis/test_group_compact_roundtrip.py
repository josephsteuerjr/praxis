import copy
import json
import os
from unittest.mock import patch

import agent
import context_policy
import frame_continuation as fc
import frame_epoch as fe
import frame_layout
import group_context as gc
import memory_life as ml
import mtproto_runner as runner
import run_manager
import work_loop
from test_coverage_vs_current import Base, ROOM


class OrdinaryGroupCompact(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "PRAXIS_FRAME_EPOCH": "1",
            "PRAXIS_FRAME_EPOCH_ROOMS": "*",
            "PRAXIS_FRAME_HEAD_STABLE": "1",
            "PRAXIS_FRAME_EPOCH_MAX_CHARS": "400000",
            "PRAXIS_FRAME_CONTINUATION": "on",
            "PRAXIS_FRAME_TAPE_HANDS": "on",
            "PRAXIS_DIALOGUE_ROLES": "1",
            "PRAXIS_CHAT_REPLY_HAND": "on",
            "PRAXIS_TOOLS_POINTERS": "on",
            "PRAXIS_KEAT": "off",
            "PRAXIS_KEAT_CAPTURE": "off",
            "PRAXIS_FRAME_V6": "off",
        }))
        self.enterContext(patch.object(context_policy, "read", return_value={
            **context_policy.LEGACY, "continuation_mode": "legacy",
            "tool_inline_chars": 4000,
        }))
        self.enterContext(patch.multiple(
            fe, STORE=self.tmp/"epochs", _RECEIPT_CACHE=None))
        self.enterContext(patch.multiple(
            gc, GROUPS_DIR=self.tmp/"groups", _KEY_CACHE={}))
        self.enterContext(patch.object(
            agent, "_RUN_MANAGER", run_manager.RunManager(self.tmp)))
        self.enterContext(patch.object(agent.llm, "configured", return_value=True))
        self.enterContext(patch.object(
            runner, "_route_from_state",
            return_value=runner.telegram_topics.route_from_conversation_id(ROOM)))
        self.enterContext(patch.object(
            runner, "_room_policy_for_state", return_value={"context_hot": 1}))
        self.addCleanup(fe.reset)
        self.addCleanup(frame_layout.reset)

    def turn(self, mid, query):
        wake = runner._group_trigger_snapshot(
            ROOM, mid=mid, message_ts=float(mid), kind="reply",
            addressed=True, query=query, name="Alice", sender_id=2,
            is_owner=False, known=True, family=False)
        tape = wake.epoch_snapshot
        self.assertIsNotNone(tape)
        history, current = runner._group_dialogue(wake.turns_snapshot, exact=True)
        self.assertTrue(history and current)
        ctx = agent.ChannelContext(
            chat_id=ROOM, room_id=ROOM, principal_id=2, is_dm=False,
            known=True, addressed=True, address_kind="reply",
            address_message_id=mid, origin_message_id=mid,
            origin_text=query, telegram_root_group=True)
        with fe.bind(ROOM, tape["anchor"], tape=tape):
            turn = agent.voice_turn_envelope(
                ROOM, wake.context_snapshot, "Alice", ctx=ctx,
                history=history, current_text=current)
        self.assertFalse(turn.failed or turn.deferred, turn)
        self.assertTrue(turn.run_id)
        self.assertFalse(turn.text)
        self.addCleanup(work_loop.release, turn.run_id)
        return turn, tape

    def test_current_group_without_pointers(self):
        with patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='off', PRAXIS_FRAME_V6='serve'):
            self.test_reply_read_write_close_and_next_turn()

    def test_reply_read_write_close_and_next_turn(self):
        # Deliberately sparse IDs, mixed authors, 860 rows but few role blocks.
        previous = 'Предыстория. ' * 860 + 'Прежняя открытая нить.'
        prior = self._compact([self._msg(1, 'earlier')], summary=previous)
        rows = []
        for i in range(1, 861):
            own = i in {51, 859}
            actor = "Praxis" if own else "Alice"
            rows.append(ml.append_event(
                "conversation_message", chat_id=ROOM, actor=actor,
                direction="out" if own else "in", source="telegram",
                source_id=str(1000 + 2*i), ts=float(1000 + 2*i),
                text=f"{actor}: row-{i:04d} " + "ю"*232,
                meta={"is_dm": False}))
        self.assertEqual(len(ml.rebuild_state(ROOM)["hot"]), 860)
        seen, sent, receipts = [], [], []
        summary = "Я сначала сомневалась, но Alice уточнила план. " + "Ход беседы. " * 270 + "Ждём решения."
        answer = "Спасибо, теперь ясно."

        def bridge(chat, text, reply_to=""):
            sent.append((str(chat), text))
            # Simulate the accepted Telegram send entering canonical history.
            ml.record_message(ROOM, "Praxis: " + text, actor="Praxis",
                              direction="out", source_id="2722",
                              is_dm=False, ts=2722.0)
            return f"Отправила → группа (chat_id={ROOM}, message_id=2722)"

        def result(messages, call_id):
            block, = [
                b for m in messages if isinstance(m["content"], list)
                for b in m["content"]
                if b.get("type") == "tool_result"
                and b.get("tool_use_id") == call_id
            ]
            # Decode exactly the JSON body, permitting the durable ResultRef footer.
            return json.JSONDecoder().raw_decode(block["content"].lstrip())[0]

        def call(cid, name, **args):
            return agent.llm.LLMResponse(stop_reason="tool_use", blocks=[
                dict(type="tool_use", id=cid, name=name, input=args)])

        def provider(role, *, messages, tools, **kwargs):
            seen.append((role, copy.deepcopy(messages), copy.deepcopy(tools)))
            receipts.append(fc.receipt())
            n = len(seen)
            if n == 1:
                return call("say", "reply", text=answer, reply_to=f"{ROOM}/2720")
            if n == 2:
                return call("inspect", "compact_prepare", from_id=1002, to_id=2220)
            if n == 3:
                prepared = result(messages, "inspect")
                return call("write", "compact_write",
                            snapshot=prepared["snapshot"], text=summary)
            if n in (4, 5):
                return call(f"close-{n}", "end_turn", outcome="done")
            raise AssertionError("extra model call after end_turn")

        with patch.dict(agent._TELETHON, {"reply": bridge}), \
             patch.object(agent.llm, "chat", provider):
            first, before = self.turn(2720, "row-0860")
            self.assertEqual(len(seen), 4)
            self.assertEqual(sent, [(ROOM, answer)])
            self.assertEqual(work_loop.sent(first.run_id), 1)
            self.assertTrue(work_loop.finished(first.run_id))
            self.assertTrue(fc._path(ROOM).is_file())
            original = seen[0][1]
            self.assertIn("compact_prepare", str(original[-1]["content"]))
            self.assertIn("КРИТИЧЕСКИЙ ПОРОГ", str(original[-1]["content"]))
            self.assertEqual(str(original).count("ПАМЯТЬ КОМНАТЫ"), 1)
            self.assertIn("· начало свёртки ·", str(original))
            self.assertIn("· конец свёртки ·", str(original))
            self.assertNotIn("fold_offers", str(original))
            self.assertIn("compact_write", str(original[-1]["content"]))
            self.assertIn("row-0001", str(original))
            self.assertIn("row-0610", str(original))
            self.assertIn("row-0860", str(original))

            for role, messages, tools in seen:
                self.assertEqual(role, "voice")
                self.assertEqual(messages[:len(original)], original)
                schemas = {t.get("name"): t.get("input_schema") for t in tools}
                for name in ("reply", "compact_prepare", "compact_write", "end_turn"):
                    self.assertTrue(schemas.get(name), name)
                self.assertNotIn("memory_compact", schemas)

            prepared = result(seen[2][1], "inspect")
            self.assertTrue(prepared["ok"], prepared.keys())
            self.assertEqual(prepared['previous']['recap'], previous)
            self.assertEqual([r["id"] for r in prepared["messages"]],
                             list(range(1002, 2221, 2)))
            self.assertEqual([r["line"] for r in prepared["messages"]],
                             [r["text"] for r in rows[:610]])
            self.assertGreater(len(json.dumps(prepared)), 16000)
            self.assertEqual(str(original).count('▸#'), 610)
            self.assertIn('compact_prepare(from_id=1002, to_id=2220)', original[-1]['content'])
            written = result(seen[3][1], "write")
            self.assertTrue(written["ok"], written)
            self.assertEqual(written['merged_compact_id'], prior['id'])
            self.assertEqual((written["folded"], written["remaining"]), (610, 251))
            self.assertEqual(ml.read_compact(written["compact_id"], ROOM)["recap"],
                             summary)
            self.assertEqual(len(ml.iter_events(
                chat_id=ROOM, kinds={"conversation_message"})), 862)

            ml.record_message(ROOM, "Alice: next-question", actor="Alice",
                              direction="in", source_id="2724",
                              is_dm=False, ts=2724.0)
            second, after = self.turn(2724, "next-question")

        self.assertNotEqual(first.run_id, second.run_id)
        self.assertEqual(len(seen), 5)
        self.assertEqual(sent, [(ROOM, answer)])
        self.assertNotEqual(after["boundary"], before["boundary"])
        self.assertEqual(len(after["rows"]), 252)
        self.assertIsNotNone(receipts[0])
        self.assertEqual(receipts[4]["status"], "seed")
        self.assertEqual(receipts[4]["reused_messages"], 0)
        next_frame = seen[4][1]
        self.assertIn(summary, str(next_frame[0]["content"]))
        self.assertNotIn("row-0001", str(next_frame))
        self.assertNotIn("row-0610", str(next_frame))
        self.assertIn("row-0611", str(next_frame))
        self.assertIn("next-question", str(next_frame[-1]["content"]))
        self.assertIn(answer, str([m for m in next_frame if m["role"] == "assistant"]))
        self.assertNotIn(prepared["snapshot"], str(next_frame))
        self.assertNotIn("ПАМЯТЬ КОМНАТЫ", str(next_frame))
        print("ROUNDTRIP", len(before["rows"]), len(prepared["messages"]),
              len(json.dumps(prepared, ensure_ascii=False, separators=(',', ':'))),
              written["remaining"], len(after["rows"]), len(sent), receipts[4]["status"])
