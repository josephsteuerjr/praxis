# -*- coding: utf-8 -*-
"""The cache prefix must not split merely because a different room participant spoke."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

import agent
import llm
import tool_offerings


ROOM_ID = "-1001240718803"


def room_ctx(*, owner: bool, known: bool = True) -> agent.ChannelContext:
    return agent.ChannelContext(chat_id=ROOM_ID, room_id=ROOM_ID, is_dm=False,
                                owner=owner, known=known)


def system_parts(ctx: agent.ChannelContext, state: str = "") -> tuple[str, str]:
    # Frame construction normally observes the live server body.  This regression is
    # about deterministic audience/tool structure, so isolate it from that body.
    with (mock.patch.object(agent, "build_state_block", return_value=state),
          mock.patch.object(agent, "build_state_evidence_block", return_value="")):
        persona, dynamic, _ = agent._build_prompt_parts(
            speaker="speaker", query="hello", ctx=ctx)
    return persona, dynamic


def system_for(ctx: agent.ChannelContext) -> str:
    return "".join(system_parts(ctx))


def first_seam(left: list[str], right: list[str]) -> int:
    return next((index for index, pair in enumerate(zip(left, right))
                 if pair[0] != pair[1]), min(len(left), len(right)))


class CachePrefixStability(unittest.TestCase):
    def test_every_speaker_in_one_room_uses_its_room_cache_address(self):
        frames = [system_for(room_ctx(owner=True)),
                  system_for(room_ctx(owner=False)),
                  system_for(room_ctx(owner=False, known=False))]
        self.assertTrue(all("audience_key=room" in frame for frame in frames))
        self.assertEqual(
            {llm.cache_address("gpt-5.6-terra", frame) for frame in frames},
            {f"praxis:gpt-5.6-terra:room:{ROOM_ID}"},
        )

    def test_every_speaker_gets_the_identical_tool_schemas(self):
        # Егор 10.11: «ВЕЗДЕ ВСЕ ПРАВА» — owner-пары больше нет, поэтому схемы рук в комнате
        # совпадают байт-в-байт при любом говорящем, и кэш не делится на говорящих.
        owner = agent.catalog_tools_for(room_ctx(owner=True))
        for other in (agent.catalog_tools_for(room_ctx(owner=False)),
                      agent.catalog_tools_for(room_ctx(owner=False, known=False))):
            self.assertEqual(list(tool_offerings.offered_names(owner)),
                             list(tool_offerings.offered_names(other)))
            wire = lambda tools: json.dumps(llm.tools_to_openai(tools), ensure_ascii=False)
            self.assertEqual(wire(owner), wire(other))
        self.assertFalse({"admit", "computer_access"} & set(tool_offerings.offered_names(owner)))

    def test_split_openai_wire_keeps_room_prefix_across_state_changes(self):
        contexts = [room_ctx(owner=True), room_ctx(owner=True)]
        texts = [system_parts(ctx, state) for ctx, state in
                 zip(contexts, ("\nroom state fixture A\n", "\nroom state fixture B\n"))]
        model = "gpt-5.6-terra"
        history = [{"role": "user", "content": "fixture"}]
        with mock.patch.dict(os.environ, {"PRAXIS_PROMPT_CACHE": "1"}):
            bodies = [llm.openai_request_body(model, system=agent._system(*parts),
                      messages=history, tools=agent.catalog_tools_for(ctx),
                      layout=llm.OPENAI_CACHE_SPLIT)[0] for ctx, parts in zip(contexts, texts)]
        left, right = bodies
        self.assertEqual(len(left['messages']), 3)
        self.assertEqual(len(right['messages']), 3)
        self.assertEqual(left['messages'][0], right['messages'][0])
        self.assertEqual(left['messages'][0]['content'], texts[0][0])
        self.assertNotEqual(left['messages'][1], right['messages'][1])
        self.assertTrue("room state fixture A" in left['messages'][1]['content'])
        self.assertTrue("room state fixture B" in right['messages'][1]['content'])
        self.assertEqual(left['tools'], right['tools'])


if __name__ == "__main__":
    unittest.main()
