import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import frame_continuation as dm
from types import SimpleNamespace


class DmContinuation(unittest.TestCase):
    def test_first_input_survives_append_but_not_edits_or_folds(self):
        # The edition caches the observed FIRST input, not a server-side
        # dm_continuation seed. In-flight tool responses are not that input.
        rows = [dict(id=str(i), line=f"line {i}", direction='in' if i % 2 == 0 else 'out')
                for i in range(9)]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, PRAXIS_FRAME_CONTINUATION='on', PRAXIS_KEAT='off', PRAXIS_KEAT_CAPTURE='off'):
            def call(items, system='state', accept=True, room='dm1', generation=1):
                source = dict(rows=items, chat=room, source='fixture', generation=generation, cache_root=tmp)
                history, current = dm.dialogue(items)
                ctx = SimpleNamespace(is_dm=True, chat_id=room)
                def render(history, **kwargs):
                    return [dict(role=role, content=text) for role, text in history]
                messages = render(history) + [dict(role='user', content=current)]
                with dm.bind_source(source, lambda: source):
                    plan = dm.prepare(ctx=ctx, history=history, user_msg=current, messages=messages,
                                      system=system, tools=[], model_key='voice', prefix_messages=[],
                                      hands=[], render=render)
                self.assertIsNotNone(plan)
                with dm.bind(plan):
                    dm.dispatch(system=system, messages=plan.messages, tools=[])
                    if accept:
                        dm.observe(system=system, messages=plan.messages, tools=[])
                    plan.messages.append(dict(role='user', content='ephemeral-tail'))
                    return plan.path, dm.receipt()['reused_messages']

            path, _ = call(rows[:3], accept=False)
            self.assertFalse(path.exists())
            self.assertEqual(call(rows[:3])[1], 0)
            self.assertEqual(call(rows[:5])[1], 3)
            self.assertNotIn('ephemeral-tail', path.read_text(encoding='utf8'))
            rows[2]['line'] = 'corrected'
            self.assertEqual(call(rows[:7])[1], 0)
            self.assertEqual(call(rows, system='different')[1], 0)
            self.assertEqual(call(rows[4:], system='different', generation=2)[1], 0)
            self.assertEqual(call(rows, room='dm2')[1], 0)


class ForgeAddress(unittest.TestCase):
    def test_actual_dispatch_scopes_review_and_merge_with_archived_prompts(self):
        import forge_worker as worker
        import llm
        req = dict(id="review-1", task_id="task-1", role="reviewer")
        def address(request):
            return worker._chat_with_transport_retry(request, request_path=Path("request"),
                    system="old frozen prompt", messages=[], tools=[], logical_iteration=1)
        def transport(*args, system, **kwargs):
            return llm.cache_address("model", system)
        with patch.object(worker, "_control"), patch.object(llm, "chat", side_effect=transport), \
                patch.dict(os.environ, PRAXIS_CACHE_KEY="on"):
            first = address(req)
            self.assertEqual(address(req), first)
            self.assertNotEqual(address(dict(req, id="review-2")), first)
            self.assertNotEqual(address(dict(req, task_id="task-2")), first)
            self.assertIn(":forge_merger:", address(dict(req, role="worker", source_update={"id":"x"})))
            self.assertNotIn("forge_", llm.cache_address("model", "private owner channel"))
