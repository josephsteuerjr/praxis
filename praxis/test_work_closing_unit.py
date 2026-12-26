"""Autonomous: only Python, work_closing.py and the supplied tool_offerings.py."""
import unittest
from types import SimpleNamespace

import work_closing as close


class ClosingProof(unittest.TestCase):
    def setUp(self):
        self.tools = [{"name": "coding_session"}, {"name": "end_turn"}, {"name": "call"}]
        self.end = dict(type="tool_use", id="close", name="end_turn",
                        input=dict(outcome="done", note=None))
        self.other = dict(type="tool_use", id="send", name="send_message", input={})

    def test_native_singleton_and_strict_null(self):
        self.assertEqual(close.native_request([{"type": "text", "text": "ok"}, self.end], self.tools),
                         dict(id="close", raw=self.end["input"], args={"outcome": "done"}))
        self.assertIsNone(close.native_request([self.other], self.tools))
        # Domain validation is still performed by tool_end_turn.
        missing = dict(self.end, input={"outcome": "blocked"})
        self.assertEqual(close.native_request([missing], self.tools)["args"], missing["input"])

    def test_no_batch_wrapper_fragment_or_unoffered(self):
        wrapper = dict(self.end, name="call", input={"name": " end_turn ", "args_json": "{}"})
        for blocks in ([self.end, self.other], [self.other, self.end], [self.end, self.end],
                       [wrapper], [self.end, {"type": "tool_use_fragment"}],
                       [dict(self.end, input={"note": 1})], [dict(self.end, input={"x": None})]):
            with self.subTest(blocks=blocks), self.assertRaises(ValueError):
                close.native_request(blocks, self.tools)
        with self.assertRaises(ValueError):
            close.native_request([self.end], [{"name": "call"}])

    def test_actual_execution_needs_original_request(self):
        request = close.native_request([self.end], self.tools)
        ctx = SimpleNamespace(run_id="r")
        args = request["args"]
        e = dict(tool="end_turn", run_id="r", call_id="close", args=args,
                 model_request=dict(tool="end_turn", args=request["raw"]), _linked_end=request)
        self.assertEqual(close.execution_request(e, ctx, "end_turn", args), request)
        for change in (dict(run_id="other"), dict(call_id="hand-1"),
                       dict(replay="read_only"), dict(_linked_end=None),
                       dict(model_request={"tool": "call", "args": args})):
            self.assertIsNone(close.execution_request(dict(e, **change), ctx, "end_turn", args))
        self.assertIsNone(close.execution_request(e, ctx, "send_message", args))
        self.assertIsNone(close.execution_request(e, ctx, "end_turn", {"outcome": "wait"}))

    def test_stamp_pins_exact_claim_and_decision(self):
        claim = dict(run_id="r", version=3, keys=["k"], proof={"sha256": "a"},
                     wakes=["w"], goal="g", bundle="bundle")
        origin = dict(call_key="c", run_id="r", call_id="d", request_sha256="q")
        def stamp(c=claim, start="s", who=origin, act="block", rev=7):
            return close.seal(c, start, who, act, rev)
        proof = stamp()
        self.assertEqual(stamp(dict(claim, close_only=proof, stop_requested=True)), proof)
        for changed in (dict(version=4), dict(run_id="another"), dict(keys=["x"]),
                        dict(proof={"sha256": "b"}), dict(wakes=["x"]), dict(bundle="new")):
            self.assertNotEqual(stamp(dict(claim, **changed)), proof)
        for changed in (dict(start="x"), dict(who=dict(origin, call_id="x")),
                        dict(act="finish"), dict(rev=8)):
            self.assertNotEqual(stamp(**changed), proof)


if __name__ == "__main__":
    unittest.main()
