from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import agent
import llm
import media
import run_context
import run_manager
import run_resume
import test_layer7
import tool_offerings
import tool_profile


FIXTURE_DEPLOY = "1" * 40
SAMPLE = [{"name": name} for name in ("shell", "fs_read", "recall", "tool_profile", "call", "describe")]


class ToolProfileLedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.base = Path(self.dir.name)
        self.path = self.base / "memory" / "tool_offerings" / "events.jsonl"
        self.known = tool_offerings.local_function_names(SAMPLE)
        self.pinned = self.known & tool_offerings.PROFILE_CORE
        self.assertFalse(tool_profile.load(self.base).active)
        self.first = tool_profile.initialize(self.base, deploy_sha=FIXTURE_DEPLOY, catalog=SAMPLE)

    def change(self, action, revision, **kwargs):
        return tool_profile.change(
            self.base, action=action, expected_revision=revision, reason="fixture reason",
            run_id="run-profile-fixture", known=self.known, pinned=self.pinned,
            scope=kwargs.pop("scope", "global"), room_id=kwargs.pop("room_id", ""), **kwargs,
        )[0]

    def test_append_complete_state_room_reset_and_rollback(self):
        one = self.path.read_bytes()
        self.assertEqual(self.first["actor"], f"deploy:{FIXTURE_DEPLOY}")
        self.assertEqual(self.first["state"], {"mode": "full", "native": sorted(self.known)})
        self.assertEqual(tool_profile.initialize(self.base, deploy_sha=FIXTURE_DEPLOY,
                                                 catalog=SAMPLE), self.first)
        self.assertEqual(self.path.read_bytes(), one)
        global_policy = self.change("set", 1, mode="pointers", native=["shell"])
        self.assertEqual(global_policy["state"]["native"], sorted(self.pinned | {"shell"}))
        room = {"scope": "room", "room_id": "-1001"}
        override = self.change("add", 2, names=["fs_read"], **room)
        self.assertEqual(override["state"]["native"], sorted(self.pinned | {"shell", "fs_read"}))
        removed = self.change("remove", 3, names=["shell"], **room)
        self.assertEqual(removed["state"]["native"], sorted(self.pinned | {"fs_read"}))
        current = tool_profile.load(self.base)
        self.assertEqual(current.effective("-1001"), removed)
        self.assertEqual(current.effective("-1002"), global_policy)
        reset = self.change("reset", 4, **room)
        self.assertIsNone(reset["state"])
        self.assertEqual(tool_profile.load(self.base).effective("-1001"), global_policy)
        rollback = self.change("rollback", 5, rollback_of=override["event_id"], **room)
        self.assertEqual(rollback["state"], override["state"])
        self.assertEqual(rollback["supersedes"], reset["event_id"])
        restored = self.change("reset", 6)
        self.assertEqual(restored["state"], self.first["state"])
        self.assertTrue(self.path.read_bytes().startswith(one))
        self.assertEqual(tool_profile.load(self.base).revision, 7)

    def test_conflicts_and_invalid_requests_leave_journal_unchanged(self):
        self.change("set", 1, mode="pointers", native=["shell"])
        original = self.path.read_bytes()
        with self.assertRaises(tool_profile.RevisionConflict) as conflict:
            self.change("add", 1, names=["fs_read"])
        self.assertEqual(conflict.exception.revision, 2)
        invalid = [
            ("set", {"mode": "pointers", "native": ["fs_reed"]}, "fs_read"),
            ("set", {"mode": "pointers"}, "native"),
            ("set", {"mode": "pointers", "native": [], "names": []}, "операции"),
            ("remove", {"names": ["tool_profile"]}, "обязательны"),
            ("add", {"names": []}, "хотя бы"),
            ("add", {"names": ["fs_read", "fs_read"]}, "повторяющиеся"),
            ("reset", {"scope": "room", "room_id": "-100__topic__4"}, "канонический"),
            ("rollback", {"scope": "room", "room_id": "-100",
                          "rollback_of": self.first["event_id"]}, "того же scope"),
        ]
        for action, args, expected in invalid:
            with self.subTest(action=action, args=args), self.assertRaisesRegex(tool_profile.ProfileError, expected):
                self.change(action, 2, **args)
        with self.assertRaisesRegex(tool_profile.ProfileError, "причина"):
            tool_profile.change(
                self.base, action="reset", scope="global", room_id="", expected_revision=2,
                known=self.known, pinned=self.pinned, reason="", run_id="",
            )
        self.assertEqual(self.path.read_bytes(), original)

    def test_two_writers_compete_for_the_same_revision(self):
        gate = threading.Barrier(2)

        def writer(name):
            gate.wait(timeout=5)
            try:
                return self.change("set", 1, mode="pointers", native=[name])
            except tool_profile.RevisionConflict as exc:
                return exc.revision

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(writer, ("fs_read", "shell")))
        written, = [result for result in results if isinstance(result, dict)]
        self.assertIn(2, results)
        self.assertEqual(tool_profile.load(self.base).events[-1], written)
        self.assertEqual(tool_profile.load(self.base).revision, 2)

    def test_corruption_uses_full_and_does_not_replace_bytes(self):
        original = self.path.read_bytes()
        for damage in (b'{"schema":"torn"', b'{"schema":"future"}\n', b'\n'):
            with self.subTest(damage=damage):
                damaged = original + damage
                self.path.write_bytes(damaged)
                state = tool_profile.load(self.base)
                self.assertTrue(state.active)
                self.assertTrue(state.diagnostic)
                with mock.patch.dict(os.environ, PRAXIS_TOOL_PROFILE_OVERRIDE="pointers"):
                    self.assertEqual(state.select("")["mode"], "full")
                with self.assertRaises(tool_profile.ProfileError):
                    self.change("reset", 1)
                self.assertEqual(self.path.read_bytes(), damaged)

    @unittest.skipIf(os.name == "nt", "symlink creation is not normally available on Windows")
    def test_symlink_cannot_supply_or_receive_the_ledger(self):
        outside = self.base / "outside.jsonl"
        outside.write_bytes(self.path.read_bytes())
        self.path.unlink()
        self.path.symlink_to(outside)
        before = outside.read_bytes()
        self.assertTrue(tool_profile.load(self.base).diagnostic)
        with self.assertRaises(tool_profile.ProfileError):
            self.change("reset", 1)
        self.assertEqual(outside.read_bytes(), before)


class ToolProfileRuntimeTests(test_layer7.Base):
    def setUp(self):
        super().setUp()
        self.manager = run_manager.RunManager(self.tmp)
        self.enterContext(mock.patch.object(agent, "_RUN_MANAGER", self.manager))
        self.enterContext(mock.patch.object(agent, "_MEDIA_SPOOL", media.MediaSpool(self.tmp / "workspace/media")))
        self.enterContext(mock.patch.object(agent.social, "owner_id", return_value="100"))
        self.enterContext(mock.patch.dict(os.environ, PRAXIS_TOOLS_POINTERS="on",
                                          PRAXIS_TOOL_PROFILE_OVERRIDE=""))
        self.channel = agent.ChannelContext(
            chat_id="100", room_id="100", principal_id="100", owner=True, is_dm=True,
            known=True, addressed=True, address_message_id=7, address_kind="direct",
        )

    def initialize(self):
        catalog = agent.catalog_tools_for(self.channel, include_profile=False)
        return tool_profile.initialize(self.tmp, deploy_sha=FIXTURE_DEPLOY, catalog=catalog)

    def test_clip_reader_present_in_persisted_model_input(self):
        context = self.run_context("clip")
        seen = []
        def provider(*args, **kwargs):
            seen.append(kwargs["system"])
            return SimpleNamespace(blocks=[], text="fixture", stop_reason="end_turn")
        self.voice(context, provider)
        self.assertIn("h.video_read(path, question", json.dumps(seen))
        saved = self.results(context, "model_input")
        self.assertIn("h.video_read(path, question", json.dumps(saved[0]["system"]))
        self.assertIn("python", json.dumps(saved[0]["tools"]))

    def run_context(self, suffix):
        return agent._create_durable_run(
            ctx=self.channel, kind="chat_turn", goal="fixture profile",
            conversation="profile fixture", run_id=f"run-profile-{suffix}",
        )

    def voice(self, context, provider):
        with run_context.bind_run(context), mock.patch.object(agent.llm, "chat", side_effect=provider):
            return agent._voice("profile fixture", [], "Егор", ctx=self.channel)

    def results(self, context, kind):
        return [
            run_resume.read_full_json_result(self.manager, context.run_id, row["result"])
            for row in self.manager.events(context.run_id) if row["kind"] == kind
        ]

    def pause(self, context):
        self.manager.transition(
            context.run_id, "paused", expected="running",
            reason="process restarted; no uncertain side effect observed",
        )

    def test_dormant_full_then_profiled_full_and_restricted_guest(self):
        with mock.patch.dict(os.environ, PRAXIS_TOOLS_POINTERS="off"):
            old = agent.offered_tools_for(self.channel)
            self.assertEqual(old, agent.catalog_tools_for(self.channel, include_profile=False))
            self.assertIsNone(agent._tool_offering_plan(self.channel))
            self.initialize()
            plan = agent._tool_offering_plan(self.channel)
        self.assertEqual(plan.profile["mode"], "full")
        self.assertEqual(plan.profile["env_override"], "PRAXIS_TOOLS_POINTERS=off")
        self.assertEqual(plan.profile["on_demand_names"], [])
        self.assertEqual(plan.profile["pointer_text"], "")
        self.assertEqual([tool for tool in plan.tools if tool.get("name") not in
                          {"describe", "call", "tool_profile"}], old)
        guest = agent.ChannelContext(owner=False, principal_id='200')
        self.assertIsNone(agent._tool_offering_plan(guest))
        self.assertNotIn('tool_profile', tool_offerings.local_function_names(agent.offered_tools_for(guest)))

    def test_forge_override_limits_authored_pointers_to_structural_run_context(self):
        catalog = agent.catalog_tools_for(self.channel, include_profile=True)
        known = tool_offerings.local_function_names(catalog)
        pinned = known & tool_offerings.PROFILE_CORE
        initial = self.initialize()
        work = run_context.RunContext.create(
            kind="task_window", goal="fixture work", principal_id="praxis:self", scope="owner",
        )
        forge = run_context.RunContext.create(
            kind="coding_window", goal="fixture work", principal_id="praxis:self",
            scope="owner", forge_task_id="code-fixture",
        )
        chat = run_context.RunContext.create(
            kind="chat_turn", goal="Forge task_window", principal_id="100", scope="owner",
        )

        def mode(context):
            with run_context.bind_run(context):
                plan = agent._tool_offering_plan(self.channel)
            self.assertEqual(plan.catalog, catalog)
            return plan

        with mock.patch.dict(os.environ, PRAXIS_TOOL_PROFILE_OVERRIDE="forge"):
            self.assertEqual(mode(work).profile["mode"], "full")
            authored, _, _ = tool_profile.change(
                self.tmp, action="set", scope="global", room_id="", expected_revision=1,
                known=known, pinned=pinned, reason="fixture canary", run_id="run-fixture",
                mode="pointers", native=["fs_read"],
            )
            for bound in (work, forge):
                projected = mode(bound)
                self.assertEqual(projected.profile["mode"], "pointers")
                self.assertEqual(projected.profile["source_event_id"], authored["event_id"])
                self.assertEqual(projected.profile["env_override"], "PRAXIS_TOOL_PROFILE_OVERRIDE=forge")
            self.assertEqual(mode(chat).tools, catalog)
            self.assertEqual(agent._tool_offering_plan(self.channel).tools, catalog)
            with mock.patch.dict(os.environ, PRAXIS_TOOLS_POINTERS="off"):
                self.assertEqual(mode(work).tools, catalog)
            rollback, _, _ = tool_profile.change(
                self.tmp, action="rollback", scope="global", room_id="", expected_revision=2,
                known=known, pinned=pinned, reason="fixture restore", run_id="run-fixture",
                rollback_of=initial["event_id"],
            )
            restored = mode(work)
            self.assertEqual(restored.profile["source_event_id"], rollback["event_id"])
            self.assertEqual(restored.tools, catalog)
            self.assertEqual(projected.profile["mode"], "pointers")

    def test_profile_changes_next_input_and_resume_keeps_exact_v2(self):
        self.initialize()
        self.offer_test_tool("test_deferred")
        before = self.run_context("before")
        call = {
            "type": "tool_use", "name": "tool_profile", "id": "profile-edit",
            "input": {"action": "set", "scope": "global", "mode": "pointers",
                      "native": ["fs_read"], "expected_revision": 1, "reason": "fixture change"},
        }

        class SimulatedCrash(BaseException):
            pass

        observed = []

        def provider(*args, **kwargs):
            observed.append(copy.deepcopy(kwargs))
            if len(observed) == 1:
                return SimpleNamespace(blocks=[call], text="", stop_reason="tool_use")
            raise SimulatedCrash

        with self.assertRaises(SimulatedCrash):
            self.voice(before, provider)
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0]["tools"], observed[1]["tools"])
        self.assertEqual(observed[0]["system"], observed[1]["system"])
        old_inputs = self.results(before, "model_input")
        self.assertEqual([value["tool_profile"]["mode"] for value in old_inputs], ["full", "full"])
        self.assertEqual([value["tool_profile"]["revision"] for value in old_inputs], [1, 1])
        first, checkpoint = self.results(before, "run_checkpoint")
        self.assertEqual(first["iteration"], 0)
        self.assertEqual(checkpoint["schema"], run_resume.CHECKPOINT_SCHEMA_V2)
        self.assertEqual(checkpoint["catalog"], old_inputs[0]["catalog"])
        self.assertEqual(checkpoint["tools"], observed[0]["tools"])
        self.assertEqual(tool_profile.load(self.tmp).revision, 2)
        self.pause(before)
        plan = run_resume.plan_resume(self.manager, before.run_id)
        self.assertEqual(plan.kind, "continue_checkpoint", plan.reason)
        self.assertEqual(plan.checkpoint["tool_profile"], checkpoint["tool_profile"])
        restored = {}

        def terminal(**kwargs):
            restored.update(kwargs)
            restored["profile"] = agent._TOOL_OFFERING.get().profile
            restored["description"] = agent.tool_describe("test_deferred")
            return "resumed test"

        with mock.patch.object(agent, "_terminal_tool_loop", side_effect=terminal), \
                mock.patch.object(agent, "guard_outbound_reply", side_effect=lambda text, *_a, **_kw: text), \
                mock.patch.dict(os.environ, PRAXIS_TOOLS_POINTERS="off"):
            report = agent.resume_durable_run(before.run_id)
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(restored["tools"], observed[0]["tools"])
        self.assertEqual(restored["profile"], old_inputs[0]["tool_profile"])
        self.assertIn("test-only tool", restored["description"])
        after = self.run_context("after")
        query = {"type": "tool_use", "name": "tool_profile", "id": "profile-show",
                 "input": {"action": "show", "scope": "global"}}
        pointer = {"type": "tool_use", "name": "call", "id": "deferred-call",
                   "input": {"name": "test_deferred", "args_json": "{}"}}
        final = SimpleNamespace(blocks=[], text="test done", stop_reason="end_turn")
        implementation = mock.Mock(return_value="deferred result")
        with mock.patch.dict(agent.TOOL_IMPL, {"test_deferred": implementation}):
            self.voice(after, [
                SimpleNamespace(blocks=[query, pointer], text="", stop_reason="tool_use"), final,
            ])
        implementation.assert_called_once_with()
        next_input, next_iteration = self.results(after, "model_input")
        self.assertEqual(next_iteration["tools"], next_input["tools"])
        next_profile = next_input["tool_profile"]
        self.assertEqual((next_profile["mode"], next_profile["revision"]), ("pointers", 2))
        self.assertIn("test_deferred", next_profile["on_demand_names"])
        self.assertNotIn("test_deferred", tool_offerings.local_function_names(next_input["tools"]))
        self.assertIn("test_deferred()", next_profile["pointer_text"])
        self.assertIn(next_profile["pointer_text"].strip(), llm.system_text(next_input["system"]))
        durable = [row for row in self.manager.events(after.run_id)
                   if row.get("call_id") == "deferred-call"
                   and row["kind"] in {"tool_started", "tool_result"}]
        self.assertEqual([(row["kind"], row.get("tool") or row["name"]) for row in durable],
                         [("tool_started", "test_deferred"), ("tool_result", "test_deferred")])
        show, = [row for row in self.manager.events(after.run_id)
                 if row.get("call_id") == "profile-show" and row["kind"] == "tool_result"]
        report = json.loads(run_resume.read_full_result_bytes(
            self.manager, after.run_id, show["result"], max_bytes=100_000,
        ))
        self.assertEqual(report["global_policy"]["revision"], 2)
        self.assertEqual(report["expected_revision"], 2)
        self.assertEqual(report["frozen"]["native_names"], next_profile["native_names"])
        self.assertIs(report["usage_recommendations"]["applied_automatically"], False)

    def test_initial_checkpoint_recovers_interrupted_first_provider_call(self):
        self.initialize()
        context = self.run_context("first-provider")
        with self.assertRaisesRegex(RuntimeError, "provider stopped"):
            self.voice(context, mock.Mock(side_effect=RuntimeError("provider stopped")))
        self.pause(context)
        plan = run_resume.plan_resume(self.manager, context.run_id)
        self.assertEqual(plan.kind, "continue_checkpoint", plan.reason)
        self.assertEqual(plan.checkpoint["iteration"], 0)
        self.assertEqual(plan.checkpoint["schema"], run_resume.CHECKPOINT_SCHEMA_V2)

    def test_existing_run_cannot_issue_a_second_initial_profile(self):
        self.initialize()
        context = self.run_context("one-initial-profile")
        with self.assertRaisesRegex(RuntimeError, "provider stopped"):
            self.voice(context, mock.Mock(side_effect=RuntimeError("provider stopped")))
        original, = self.results(context, "run_checkpoint")
        with mock.patch.dict(os.environ, PRAXIS_TOOL_PROFILE_OVERRIDE="pointers"):
            provider = mock.Mock()
            with self.assertRaises(agent.RunStopped):
                self.voice(context, provider)
        provider.assert_not_called()
        self.assertEqual(self.results(context, "run_checkpoint"), [original])

    def test_fingerprints_and_cache_address_reject_a_changed_descriptor(self):
        self.initialize()
        plan = agent._tool_offering_plan(self.channel)
        checkpoint = {
            "schema": run_resume.CHECKPOINT_SCHEMA_V2, "tools": plan.tools,
            "iteration": 0, "system": "original", "messages": [], "outbound": [], **plan.evidence(),
        }
        run_resume.validate_checkpoint(checkpoint)
        damaged = copy.deepcopy(checkpoint)
        damaged["catalog"][0]["description"] = "different descriptor"
        with self.assertRaises(run_resume.ResumeEvidenceError):
            run_resume.validate_checkpoint(damaged)
        tools = plan.tools
        changed = copy.deepcopy(tools)
        changed[0]["description"] = "changed with the name held fixed"
        self.assertEqual(tool_offerings.fingerprint(tools), tool_offerings.fingerprint(changed))
        self.assertNotEqual(tool_offerings.content_fingerprint(tools),
                            tool_offerings.content_fingerprint(changed))
        with mock.patch.object(llm, "cache_address", return_value="room-base"):
            original = llm._tool_cache_address("fixture", "", tools)
            self.assertNotEqual(original, llm._tool_cache_address("fixture", "", changed))
            self.assertEqual(original, llm._tool_cache_address("fixture", "", plan.tools))
            self.assertEqual(llm._tool_cache_address("fixture", "", [{"name": "other"}]), "room-base")

    def test_room_scope_and_rollback_restore_wire_bytes_and_cache(self):
        self.initialize()
        owner = agent.ChannelContext(chat_id="-100__topic__7", room_id="-100",
                                     principal_id="100", owner=True, known=True, is_dm=False)
        other = agent.ChannelContext(chat_id="-100__topic__9", room_id="-100",
                                     principal_id="100", owner=True, known=True, is_dm=False)
        known = tool_offerings.local_function_names(agent.catalog_tools_for(owner))
        pinned = known & tool_offerings.PROFILE_CORE

        def write(action, revision, **kwargs):
            return tool_profile.change(
                self.tmp, action=action, scope="room", room_id="-100",
                expected_revision=revision, reason="fixture room change", run_id="run-room",
                known=known, pinned=pinned, **kwargs,
            )[0]

        first = write("set", 1, mode="pointers", native=["fs_read"])
        original = agent._tool_offering_plan(owner)
        self.assertEqual(original.tools, agent._tool_offering_plan(other).tools)
        write("add", 2, names=["fs_ls"])
        changed = agent._tool_offering_plan(other)
        self.assertNotEqual(original.tools, changed.tools)
        write("rollback", 3, rollback_of=first["event_id"])
        rolled_back = agent._tool_offering_plan(other)
        self.assertEqual(rolled_back.tools, original.tools)
        self.assertEqual(rolled_back.profile["pointer_text"], original.profile["pointer_text"])
        with mock.patch.object(llm, "cache_address", return_value="room-base"):
            self.assertEqual(llm._tool_cache_address("m", "", rolled_back.tools),
                             llm._tool_cache_address("m", "", original.tools))
        damaged = dict(rolled_back.evidence(), tools=rolled_back.tools)
        damaged["tool_profile"]["authored_native"] = ["fs_ls"]
        with self.assertRaisesRegex(tool_offerings.ToolOfferingError, "catalog projection"):
            tool_offerings.OfferingPlan.from_evidence(damaged)
        background = agent.ChannelContext(is_dm=True, principal_id="praxis:self")
        self.assertNotIn("reply", tool_offerings.local_function_names(
            agent.offered_tools_for(background, agent._tool_offering_plan(background)),
        ))
