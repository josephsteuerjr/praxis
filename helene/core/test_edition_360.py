"""End-to-end boundaries specific to the published edition. No live account."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import agent
import forge_wire as wire
import llm
import memory_life as life
import run_context
import run_manager
import work_lifecycle as work


class Edition(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = run_manager.RunManager(self.root)
        self.enterContext(patch.object(agent, "_runs", return_value=self.manager))
        self.enterContext(patch.object(agent.llm, "configured", return_value=True))
        self.enterContext(patch.object(agent.turns, "record"))
        self.enterContext(patch.dict(os.environ, PRAXIS_LINKED_WORK="pilot-v2"))

    @unittest.skipUnless(os.name == "nt", "Windows Job custody")
    def test_dead_pid_alone_cannot_attest_an_empty_job(self):
        import forge
        (self.root / "request.json").write_text(json.dumps(dict(
            supervisor_pid=99999999, supervisor_started_at="T0")))
        with patch.object(forge, "_pid_alive", return_value=False):
            self.assertFalse(forge._writer_ended(self.root))
            (self.root / "stop.json").write_text(json.dumps({"state": "settled"}))
            self.assertTrue(forge._writer_ended(self.root))

    def test_owner_route_opens_exactly_one_reply_during_a_roomless_turn(self):
        ctx = agent.ChannelContext(owner=True, known=True, is_dm=True, chat_id=None)
        self.addCleanup(agent._TURN_CHANNEL.reset, agent._TURN_CHANNEL.set(ctx))
        self.addCleanup(agent._OWNER_REPLY_ROUTE.reset, agent._OWNER_REPLY_ROUTE.set({}))
        self.enterContext(patch.object(agent.work_loop, "reply_hand_enabled", return_value=True))
        tools = []
        owner = {"role": "user", "owner_direct": {"source": "window", "chat_id": "window"}}
        for invalid in ([], [dict(owner, role="assistant")], [{"role": "user", "owner_direct": {}}]):
            agent._sync_owner_reply_route(invalid)
            agent._offer_reply_for_owner_route(tools)
            self.assertEqual(tools, [])
        agent._sync_owner_reply_route([owner])
        for _ in range(2):
            agent._offer_reply_for_owner_route(tools)
        self.assertEqual([tool["name"] for tool in tools], ["reply"])
        self.assertEqual(agent.reply_routes.resolve(
            agent._OWNER_REPLY_ROUTE.get(), "owner:window", None), ("window", ""))

    def test_resume_read_in_separate_code_and_data_trees(self):
        home, repo = self.root / "data", self.root / "code"
        home.mkdir()
        repo.mkdir()
        self.enterContext(patch.object(agent.workshop, "BASE", home))
        self.enterContext(patch.object(agent.workshop, "REPO", repo))
        raw = "alphaβ\nsecond\n".encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        for target, address in ((repo / "code.py", str(repo / "code.py")), (home / "local", "local")):
            target.write_bytes(raw)
            page = json.loads(agent.tool_fs_read(address, start=1, start_char=5, expected_sha256=digest))
            self.assertEqual(page["text"], "β\nsecond\n")
            self.assertEqual(page["sha256"], digest)
            self.assertEqual(agent.workshop._resolve_read(page["path"]), target)
            target.write_bytes(raw + b"x")
            self.assertEqual(agent.tool_fs_read(address, expected_sha256=digest).outcome, "refused")
        binary = repo / "binary"
        binary.write_bytes(bytes([0, 255]))
        self.assertEqual(agent.tool_fs_read(str(binary),
                         expected_sha256=hashlib.sha256(binary.read_bytes()).hexdigest()).outcome, "refused")
        outside = self.root / "outside"
        outside.write_bytes(b"private-data-must-not-appear")
        self.assertIsNone(agent.workshop._resolve_read(str(outside)))
        self.assertNotIn("private-data-must-not-appear", str(agent.tool_fs_read(str(outside), start_char=1)))

    def test_task_window_road_wait_stays_paused(self):
        ids = []

        def interrupt(*args, **kwargs):
            rid = run_context.current_run().run_id
            ids.append(rid)
            self.manager.transition(rid, "paused", expected="running", reason="road_wait",
                                    details={"pause_kind": "road_wait"})
            raise agent.RunStopped(rid, "paused", "road_wait")

        with patch.object(agent, "_voice", interrupt):
            agent.task_window("read local fixture", mailbox_index="")
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.manager.manifest(ids[0])["status"], "paused")

    def test_task_window_real_failure_is_terminal(self):
        ids = []
        with patch.object(agent, "_voice", side_effect=RuntimeError("invalid fixture")):
            agent.task_window("read local fixture", mailbox_index="", on_run=ids.append)
        self.assertEqual(self.manager.manifest(ids[0])["status"], "failed")

    def test_window_is_an_explicit_source_without_telegram_number(self):
        channel = agent.ChannelContext(owner=True, known=True, is_dm=True, chat_id="window",
                                       principal_id="101", addressed=True)
        ctx = agent._create_durable_run(ctx=channel, kind="chat_turn", goal="check", conversation="test")
        choice = dict(action="accept", bounds="local", next_move="read")
        fields = dict(goal="check", success_criteria=["file"], action="start", work=choice)
        call = dict(tool="coding_session", args=fields, run_id=ctx.run_id, call_id="one",
                    model_request=dict(tool="coding_session", args=fields))
        def start(chan):
            return work.accept(call, ctx, chan, goal="check", criteria=["file"], choice=choice)
        self.assertEqual(start(channel)["address"]["channel"], "window")
        self.assertEqual(agent._telegram_reply_refs(channel), [])
        with self.assertRaises(work.Conflict):
            start(agent.ChannelContext(owner=False, is_dm=True, chat_id="window"))
        with self.assertRaises(work.Conflict):
            start(agent.ChannelContext(owner=True, is_dm=True, chat_id="window-1234abcd"))

    def test_pilot_schema_frozen_copies(self):
        chan = agent.ChannelContext(owner=True, known=True, is_dm=True, chat_id="window",
                                    principal_id="101", addressed=True)
        def props():
            tools = agent.catalog_tools_for(chan, include_profile=False)
            return next(t for t in tools if t["name"] == "coding_session")["input_schema"]["properties"]
        a = props()
        self.assertEqual(a["action"]["enum"].count("work"), 1)
        self.assertIn("observation", props()["work"]["properties"])
        with patch.dict(os.environ, PRAXIS_LINKED_WORK="off"):
            self.assertNotIn("work", props())
        self.assertIn("work", a)

    def test_early_offer_is_soft_and_never_covers_sources(self):
        with patch.object(life, "hot_bounds", return_value=(3, 20, 50, 9999)), \
                patch.dict(os.environ, PRAXIS_FOLD_OFFER="on", PRAXIS_EPOCH_ARCHIVE_EARLY="1"):
            for n in (79, 80, 81):
                rows = [dict(line="a"*30, tokens=10, ts=1), dict(line="b"*(n-30), tokens=10, ts=2)]
                pressure = life._fold_pressure(rows, place="window", tape_chars=100)
                plan = life._plan_authored_hot(rows, pressure, "window")
                self.assertEqual(bool(plan.get("due")), n >= 80)
                self.assertFalse(plan.get("hard"))
                self.assertEqual(len(rows), 2)
                with patch.dict(os.environ, PRAXIS_EPOCH_ARCHIVE_EARLY="0"):
                    self.assertFalse(life._plan_authored_hot(rows, pressure, "window")["due"])

    def test_configured_critic_adapter_observes_and_replays_exact_input(self):
        cfg = dict(roles={"voice": dict(model="offline", framework="openai", max_tokens=2048)},
                   frameworks={"openai": {"provider": "openai"}})
        self.enterContext(patch.dict(os.environ, PRAXIS_REVIEW_BOUND_V1=""))
        self.enterContext(patch.object(llm, "_config", return_value=cfg))
        policy = wire.policy(llm, {})
        self.assertEqual(policy["reserve"], 2048)
        data = []
        def payload(text):
            raw = text.encode()
            data.append(raw)
            return dict(sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw))
        journal = SimpleNamespace(payload=payload, state=dict(next_boundary="model_ready"),
                                  save=lambda *a, **kw: None)
        original = dict(policy=policy, system="test", messages=[{"role":"user","content":"sample"}], tools=[])
        probe = wire.Probe(llm, {}, journal, original, lambda: None)
        def admit(*args):
            pass
        admit.review_wire = probe
        class ReachedAdapter(BaseException):
            pass
        with llm.bind_provider_admission(admit), \
                patch.object(llm, "_call_retrying_net", side_effect=ReachedAdapter), \
                patch.object(llm, "_resolve_model", return_value="offline"), \
                self.assertRaises(ReachedAdapter):
            llm.chat("voice", system="test", messages=original["messages"], tools=[], allow_fallback=False)
        response = SimpleNamespace(provider_observation={}, model="offline")
        probe.attach(response)
        self.assertEqual(len(data), 1)
        wire.check_receipt(self.root, policy, response.provider_observation, original, raw=lambda _: data[0])
        with self.assertRaises(wire.BudgetError):
            wire.check_receipt(self.root, policy, response.provider_observation, original, raw=lambda _: b"{}")
        with self.assertRaises(wire.BudgetError):
            probe.attach(SimpleNamespace(provider_observation={"served_model":"other"}, model="offline"))

class DetachedWindow(unittest.TestCase):
    def test_snapshot_cannot_edit_the_next_read(self):
        from test_coverage_vs_current import Base, ROOM
        sample = Base()
        sample.setUp()
        self.addCleanup(sample.tearDown)
        life.append_event("conversation_message", chat_id=ROOM, source_id="7",
                          direction="in", text="fixture", source="telegram",
                          meta={"nested": [{"text": "first"}]})
        snapshot = life.epoch_snapshot(ROOM, tape_peer=ROOM)
        snapshot["hot"][0]["meta"]["nested"][0]["text"] = "changed"
        snapshot["hot"][0]["line"] = "changed"
        snapshot["current_event_ids"].clear()
        reread = life.epoch_snapshot(ROOM, tape_peer=ROOM)
        self.assertTrue(reread["current_event_ids"])
        self.assertEqual(reread["hot"][0]["line"], "fixture")
        self.assertEqual(reread["hot"][0]["meta"]["nested"][0]["text"], "first")

    def test_model_cannot_extend_a_clip_or_select_another_source(self):
        from video_adaptive import valid_window
        window = dict(video_id="clip", start_seconds=1., end_seconds=3., fps=8., width=960)
        self.assertTrue(valid_window(window, 1., 3.))
        for override in [dict(video_id="another"), dict(start_seconds=.99999), dict(end_seconds=4.),
                         dict(fps=True), dict(fps=8.1), dict(width=2048), dict(width=None),
                         dict(end_seconds=float("nan")), dict(start_seconds=2., end_seconds=2.)]:
            self.assertFalse(valid_window({**window, **override}, 1., 3.))


class VideoTrack(unittest.TestCase):
    def test_cover_art_is_not_a_video_stream(self):
        from video_read import _video_stream
        from video_adaptive import Clip
        cover = SimpleNamespace(disposition=0x401)
        movie = SimpleNamespace(disposition=1)
        streams = SimpleNamespace(video=[])
        container = SimpleNamespace(streams=streams)
        for videos in ([], [cover]):
            streams.video = videos
            with self.assertRaisesRegex(ValueError, "no_video_track"):
                Clip(container)
        streams.video = [cover, movie]
        self.assertIs(_video_stream(container), movie)

    def test_audio_offsets_survive_gaps_and_partial_overlap(self):
        from video_read import _append
        from fractions import Fraction

        def sample(start):
            return SimpleNamespace(pts=start, samples=3, time_base=Fraction(1, 16000),
                                   planes=[b"112233"])

        data = bytearray(20)
        for pts in [99, 105, 109]:
            _append(data, sample(pts), (100, 110))
        self.assertEqual(data, b"2233" + bytes(6) + b"112233" + bytes(2) + b"11")
        silence = bytearray(20)
        self.assertTrue(_append(silence, sample(150), (100, 110)))
        self.assertEqual(silence, bytes(20))
