"""Actual ordinary worker loop with a deterministic provider and mesh bridge spy."""
from __future__ import annotations

import copy
import json
import os
import types
import unittest
from contextlib import ExitStack
from unittest import mock

import forge
import forge_runtime
import forge_worker
import test_forge_wave2_server as fixtures


class Interrupted(BaseException):
    pass


def model_tools(*calls):
    return types.SimpleNamespace(text="", model="fixture", usage={}, stop_reason="tool_use",
        blocks=[{"type": "tool_use", "id": f"call-{index}", "name": name, "input": args}
                for index, (name, args) in enumerate(calls)])


def finished():
    return types.SimpleNamespace(text="done", model="fixture", usage={}, stop_reason="end_turn",
                                 blocks=[{"type": "text", "text": "done"}])


class MeshWorker(unittest.TestCase):
    unit = fixtures.ServerWave2.unit

    def setUp(self):
        fixtures.ServerWave2.setUp(self)
        stack = ExitStack()
        self.addCleanup(stack.close)
        for key, value in (("_admission_reason", ""), ("inspect", "fixture diff"), ("_event", None),
                           ("emit_unit_event", None), ("release_worker_root", None)):
            stack.enter_context(mock.patch.object(forge, key, return_value=value))
        stack.enter_context(mock.patch.object(forge_worker.llm, "_config", return_value={}))
        stack.enter_context(mock.patch.dict(os.environ, {"PRAXIS_FORGE_TRANSPORT_RETRIES": "1",
                                                         "PRAXIS_FORGE_TRANSPORT_RETRY_PAUSE_SEC": "0"}))
        self.command = stack.enter_context(mock.patch.object(forge, "mesh_command"))
        self.mail = stack.enter_context(mock.patch.object(forge, "mesh_mail", return_value=[]))
        self.seen = []

    def path(self, **fields):
        directory, _ = self.unit(**{"role": "scout", "node_id": "mapper", "mesh_version": 1,
                                    "max_iters": 5, **fields})
        return directory / "request.json"

    def run_scripted(self, path, *responses, adapter=None):
        answers = iter(responses)

        def provider(_role, **kwargs):
            self.seen.append(copy.deepcopy(kwargs))
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer() if callable(answer) else answer

        with mock.patch.object(forge_worker.llm, "chat", side_effect=provider):
            return (forge_worker.run(path) if adapter is None else
                    forge_worker._run_request(path, forge_runtime._read(path), adapter=adapter))

    def test_scoped_mesh_dispatch_and_exact_provider_inputs(self):
        dependency = {"seed": {"result": "точный\r\ntext 🙂\n" + "x" * 14000, "status": "done"}}
        path = self.path(mesh_inputs=dependency)
        mail = [{"seq": 2, "from": "seed", "message": "first peer note"}]
        self.mail.side_effect = lambda _path, *, after: [row for row in mail if row["seq"] > after]
        self.command.side_effect = lambda _task, action, _args, _key, _path: json.dumps({"action": action})
        actions = [
            {"action": "spawn", "id": "child", "brief": "Inspect", "role": "scout", "owns": ["code.py"],
             "deps": ["seed"], "phase": "map", "success_criteria": ["cite source"]},
            {"action": "send", "target": "seed", "message": "Peer finding"},
            {"action": "wait", "targets": ["child", "seed"], "mode": "all"},
            {"action": "view"},
            {"action": "read", "target": "seed", "offset": 12, "limit": 150},
            {"action": "cancel", "target": "child"},
        ]
        calls = model_tools(*[("mesh", args) for args in actions],
                            ("mesh", {"action": "view", "request_id": "spoof"}),
                            ("delegate", {"action": "spawn", "node_id": "spoof", "brief": "wrong"}),
                            ("delegate", {"action": "list"}))

        def transport_refused():
            mail.append({"seq": 7, "from": "child", "message": "arrived during transport retry"})
            error = RuntimeError("closed 429")
            error.status_code = 429
            raise error

        with mock.patch.object(forge, "agent", return_value="legacy listing") as legacy:
            self.assertEqual(self.run_scripted(path, calls, transport_refused,
                                               model_tools(("mesh", {"action": "view"})), finished), 0)
        address = str(path.resolve())
        legacy.assert_called_once_with(self.tid, "list", _parent_request_path=address)
        seen_calls = [c.args for c in self.command.call_args_list]
        self.assertEqual(len(seen_calls), len(actions) + 1)
        for (task, action, args, key, request_path), expected in zip(seen_calls, [*actions, {"action": "view"}]):
            self.assertEqual((task, action, args, request_path),
                (self.tid, expected["action"], {k: v for k, v in expected.items() if k != "action"}, address))
            self.assertRegex(key, r"^worker-[0-9a-f]{64}$")
        # call-0 occurs in both iterations but identifies two distinct intents.
        self.assertEqual(len({record[3] for record in seen_calls}), len(seen_calls))
        self.assertEqual(self.mail.call_args_list, [mock.call(address, after=0),
                         mock.call(address, after=2), mock.call(address, after=2)])

        first, rejected, retry, last = self.seen
        self.assertEqual(rejected, retry)
        for previous, following in ((first, retry), (retry, last)):
            self.assertEqual(previous["messages"], following["messages"][:len(previous["messages"])])
            self.assertEqual(previous["system"], following["system"])
        names = {row["name"] for row in first["tools"]}
        self.assertIn("mesh", names)
        self.assertNotIn("edit", names)
        opening, peer_mail = [message["content"] for message in first["messages"]]
        self.assertEqual(opening.splitlines()[0], "test")
        self.assertEqual(json.loads(opening.splitlines()[-1]), dependency)
        self.assertIn(forge.frame_language.text("mesh.mail"), peer_mail)
        self.assertEqual(json.loads(peer_mail.splitlines()[-1]), mail[:1])
        self.assertNotIn("arrived during transport retry", repr(retry["messages"]))
        self.assertEqual(json.loads(last["messages"][-1]["content"].splitlines()[-1]), mail[1:])
        self.assertEqual(repr(last["messages"]).count("first peer note"), 1)
        self.assertEqual(forge_runtime._read(path.parent / "checkpoint.json")["mesh_mail_after"], 7)

    def test_old_swarm_node_and_trusted_adapter_do_not_get_mesh(self):
        legacy = self.path(mesh_version=None, mesh_inputs={"ungranted": "UNGRANTED"})
        self.assertEqual(self.run_scripted(legacy, finished), 0)
        self.assertNotIn("mesh", {tool["name"] for tool in self.seen[0]["tools"]})
        self.assertEqual(self.seen[0]["messages"], [{"role": "user", "content": "test"}])
        trusted = types.SimpleNamespace(tools=[{"name": "inspect"}], prepare=lambda *_: None,
                    system=lambda _: "trusted", diff=lambda: "fixture diff", result_stamp=dict)
        path = self.path(uid="agent-bbbbbbbb", mesh_inputs={"ungranted": "UNGRANTED"})
        self.assertEqual(self.run_scripted(path, finished, adapter=trusted), 0)
        self.assertEqual(self.seen[-1]["tools"], trusted.tools)
        self.assertEqual(self.seen[-1]["messages"], [{"role": "user", "content": "test"}])
        self.command.assert_not_called()
        self.mail.assert_not_called()

    def test_unexpected_command_failure_is_not_a_completed_tool_or_retry(self):
        path = self.path()
        self.command.side_effect = RuntimeError("observation lost after possible effect")
        begin = model_tools(("mesh", {"action": "send", "target": "seed", "message": "one message"}))
        self.assertEqual(self.run_scripted(path, begin, finished), 2)
        self.assertEqual(len(self.seen), 1)
        checkpoint = forge_runtime.continuation_info(path.parent)
        self.assertFalse(checkpoint["safe"], checkpoint)
        self.assertEqual(checkpoint["next_boundary"], "tool_in_flight")
        self.assertEqual(self.run_scripted(path, finished), 0)  # terminal redelivery does not redo the effect
        self.command.assert_called_once()
        self.assertEqual(len(self.seen), 1)

    def test_result_event_and_mail_cursor_recover_without_redispatch(self):
        path = self.path()
        peer = {"seq": 2, "from": "seed", "message": "unique retained peer context"}
        self.mail.side_effect = lambda _path, *, after: [peer] if after < peer["seq"] else []
        output = '{"status":"recorded","message":"α — exact result"}'
        self.command.return_value = output
        event = forge_runtime.Journal.event

        def die_after_result(journal, kind, **fields):
            saved = event(journal, kind, **fields)
            if kind == "tool_result":
                raise Interrupted
            return saved

        with mock.patch.object(forge_runtime.Journal, "event", die_after_result), self.assertRaises(Interrupted):
            self.run_scripted(path, model_tools(("mesh", {"action": "view"})))
        info = forge_runtime.continuation_info(path.parent)
        self.assertTrue(info["safe"], info)
        forge_runtime.atomic_json(path.parent / "resume.json", {
            "schema": 1, "authorized": True, "old_writer_ended": True, "task_control_permits": True,
            "generation": info["generation"], "checkpoint_sha256": info["checkpoint_sha256"]})
        self.assertEqual(self.run_scripted(path, finished), 0)
        self.command.assert_called_once()
        first, continued = self.seen
        self.assertEqual(continued["messages"][:len(first["messages"])], first["messages"])
        self.assertEqual(continued["messages"][-1]["content"][0]["content"], output)
        self.assertEqual(self.mail.call_args_list,
                         [mock.call(str(path.resolve()), after=0), mock.call(str(path.resolve()), after=2)])


if __name__ == "__main__":
    unittest.main()
