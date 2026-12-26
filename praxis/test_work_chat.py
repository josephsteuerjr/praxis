"""One ordinary DM can open two independent cases before the chat turn ends."""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import agent
import run_manager
import work_store


class WorkChatTests(unittest.TestCase):
    def test_one_owner_dm_accepts_two_cases_without_forge(self):
        due = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
        text = (f"По моей команде проверь смету, а в {due.isoformat()} сверь календарь. "
                "По каждому делу сообщи результат.")
        channel = agent.ChannelContext(
            chat_id="101", principal_id=101, is_dm=True, owner=True, title="Егор",
            origin_message_id=741, origin_text=text,
            # Older messages available for replies are not commitment sources.
            reply_targets=((739, "Егор", "Предыдущий вопрос"),),
        )
        requests = {
            "estimate": dict(goal="Проверить смету", next_move="Пересчитать итог", wait_for="manual"),
            "calendar": dict(goal="Сверить календарь", next_move="Найти пересечения",
                             wait_for="time", when=due.isoformat()),
        }
        accept = agent.llm.LLMResponse(stop_reason="tool_use", blocks=[
            {"type": "tool_use", "name": "work", "id": f"accept-{slot}",
             "input": dict(action="accept", slot=slot, report_required=True, **args)}
            for slot, args in requests.items()
        ])
        close = agent.llm.LLMResponse(stop_reason="tool_use", blocks=[
            {"type": "tool_use", "name": "end_turn", "id": "close-chat", "input": {"outcome": "done"}},
        ])
        inputs = []
        responses = iter((accept, close))

        def provider(role, *, messages, tools, **kwargs):
            # The loop extends this list in place after each response.
            inputs.append((list(messages), {tool.get("name") for tool in tools}))
            return next(responses)

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agent, "BASE", tmp))
        runs = run_manager.RunManager(tmp)
        self.enterContext(patch.object(agent, "_RUN_MANAGER", runs))
        self.enterContext(patch.object(work_store, "BASE", tmp))
        self.enterContext(patch.dict(os.environ, PRAXIS_CONTINUITY="1", PRAXIS_TOOLS_POINTERS="off",
                                     PRAXIS_CHAT_REPLY_HAND="on"))
        self.enterContext(patch.object(agent.llm, "configured", return_value=True))
        self.enterContext(patch.object(agent.llm, "chat", provider))
        turn = agent.voice_turn_envelope(channel.chat_id, "Егор: " + text, "Егор", ctx=channel)

        self.assertFalse(turn.failed or turn.deferred)
        self.assertEqual(len(inputs), 2)
        (first, offered), (second, _) = inputs
        self.assertIn(text, str(first[-1]["content"]))
        self.assertIn("work", offered)
        feedback = {block["tool_use_id"]: block["content"]
                    for message in second if isinstance(message["content"], list)
                    for block in message["content"] if block["type"] == "tool_result"}
        self.assertEqual(set(feedback), {f"accept-{slot}" for slot in requests})

        origin = runs.context(turn.run_id)
        self.assertEqual((origin.kind, origin.scope, origin.principal_id, origin.origin_chat_id,
                          origin.origin_message_ids), ("chat_turn", "owner", "101", "101", (741,)))
        self.assertFalse(origin.forge_task_id)
        ids = work_store.task_ids()
        self.assertEqual(len(ids), 2)
        rows = [work_store.card(work_id) for work_id in ids]
        self.assertEqual({row["id"] for row in rows}, set(ids))
        by_goal = {row["goal"]: row for row in rows}
        for slot, args in requests.items():
            row = by_goal[args["goal"]]
            self.assertIn(row["id"], feedback[f"accept-{slot}"])
            self.assertEqual((row["kind"], row["status"]), ("continuity", "waiting"))
            self.assertNotIn(origin.run_id, row["run_ids"])
            case = row["continuity"]
            self.assertEqual(case["slot"], slot)
            self.assertIs(case["report_required"], True)
            self.assertEqual(case["next_move"], args["next_move"])
            self.assertEqual(case["wait_for"], args["wait_for"])
            self.assertEqual(case["when"], due.timestamp() if slot == "calendar" else 0)
            source = case["source"]
            self.assertEqual(source["call_id"], f"accept-{slot}")
            self.assertEqual(source["run_id"], origin.run_id)
            self.assertEqual(source["chat_id"], origin.origin_chat_id)
            self.assertEqual(source["principal_id"], origin.principal_id)
            self.assertEqual(source["message_ids"], list(origin.origin_message_ids))

        # Inspect the provider input of a later conversation and a private wake,
        # not just the helper that built a projection.
        from dataclasses import replace
        responses = iter((close, close))
        later = replace(channel, origin_message_id=742, origin_text="Как дела?")
        agent.voice_turn_envelope(later.chat_id, "Как дела?", "Егор", ctx=later)
        agent.wake_turn("Личное время")
        self.assertEqual(len(inputs), 4)
        for messages, _ in inputs[2:]:
            frame = str(messages)
            self.assertIn('work_frame', frame)
            for wid in ids:
                self.assertIn(wid, frame)
            self.assertIn('Пересчитать итог', frame)
            self.assertIn('owed', frame)
