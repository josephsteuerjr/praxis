"""Real stores, tools and event path. Only the model and outbound transport are replaced."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import agent
import forge
import run_context
import run_manager
import tasks
import work_bridge as bridge
import work_lifecycle as work
import work_receipts
import work_return as ret
from core import events
from test_work_receipts_1612 import ROOT, WORKER, save


def execution(ctx, tool, args, call):
    return dict(tool=tool, args=args, run_id=ctx.run_id, call_id=call,
                model_request=dict(tool=tool, args=args))


def turn(chat="-100222__topic__23"):
    return run_context.RunContext.create(kind="group" if chat else "task_window",
        principal_id="4321" if chat else "praxis:self", scope="group" if chat else "owner",
        goal="fixture", origin_chat_id=chat, delivery_chat_id=chat,
        origin_message_ids=[42] if chat else [])


@contextmanager
def bound(ctx, tool, args, call):
    channel = agent.ChannelContext(chat_id=ctx.origin_chat_id, is_dm=ctx.scope != "group",
                                   principal_id=ctx.principal_id,
                                   origin_message_id=42 if ctx.origin_chat_id else None,
                                   _scope_override=ctx.scope)
    with run_context.bind_run(ctx):
        token = agent._TOOL_EXECUTION.set(execution(ctx, tool, args, call))
        voice = agent._TURN_CHANNEL.set(channel)
        try:
            yield
        finally:
            agent._TURN_CHANNEL.reset(voice)
            agent._TOOL_EXECUTION.reset(token)


class Work(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "src"
        self.source.mkdir()
        self.memory = self.base / "memory"
        self.manager = run_manager.RunManager(self.base)
        self.tasks = self.memory / ".forge/tasks"
        self.ctx = turn()
        self.owner = turn(None)
        self.start_args = dict(action="start", goal="Две комнаты", target=str(self.source),
                               isolation="direct", success_criteria=["проверено"],
                               work=dict(action="accept", bounds="без отправки", next_move="тест"))
        self.voices = []
        self.enterContext(patch.dict("os.environ", PRAXIS_LINKED_WORK="pilot-v2",
                                     PRAXIS_FORGE_EVENTS="1"))
        for obj, name, value in (
            (agent, "BASE", self.base), (forge, "BASE", self.base), (forge, "TASKS_DIR", self.tasks),
            (forge, "_id", lambda prefix: ROOT), (forge, "_git_root", lambda p: None),
            (forge, "_arm_upstreams", lambda *a: None),
            (forge, "_orientation_text", lambda t: "coding-задача " + t["id"]),
            (agent, "tool_journal", lambda *a, **kw: None), (agent, "_runs", lambda: self.manager),
            (agent.llm, "configured", lambda: True), (agent.turns, "record", lambda *a, **kw: None),
            (agent, "telegram_transport_status", lambda: "unknown"), (agent, "_voice", self.voice),
            (tasks, "TASKS", self.memory / "tasks.json"), (events, "JOURNAL", self.memory / "journal"),
            (events, "DELIVERED", self.memory / "delivered.json"),
            (forge, "mark_seen", lambda *a: None)):
            self.enterContext(patch.object(obj, name, value))

    def row(self):
        return work.read(self.base, ROOT)

    def start(self, ctx=None, args=None):
        args = args or self.start_args
        with bound(ctx or self.ctx, "coding_session", args, "open"):
            return agent.tool_coding_session(**args)

    def worker(self, uid=WORKER, revision="a"):
        directory = self.tasks / ROOT / "agents" / uid
        req = dict(id=uid, task_id=ROOT, created="T0", role="worker",
                   root=str(self.source), queued_reason="", brief="fixture" + revision)
        assignment = save(directory / "request.json", req)
        result = save(directory / "result.json", dict(status="done", finished="T1", role="worker",
                      result="ok", generation=revision*32))
        save(directory / "checkpoint.json", dict(next_boundary="settled", task_id=ROOT,
             unit_id=uid, generation=revision*32, request_sha256=assignment, result_sha256=result))
        event = dict(id="evt-" + uid + revision, kind="subagent_result", source="forge",
                     dedup_key=f"forge:{ROOT}:{uid}",
                     payload=dict(schema="praxis.subagent-result.v1", task_id=ROOT, agent_id=uid,
                                  status="succeeded", forge_status="done", role="worker",
                                  started_at="T0", finished_at="T1",
                                  generation=revision*32, result_sha256=result))
        self.assertTrue(work_receipts.resolve(self.base, event)["verified"])
        return event

    def wait(self, uid=WORKER, call="wait"):
        args = dict(kind="wake", goal="разобрать", after_forge_task=ROOT, after_forge_agent=uid)
        with bound(self.ctx, "remind_self", args, call):
            return agent.tool_remind_self(**args)

    def choice(self, action, *, call="decide", revision=None, ctx=None, **fields):
        chosen = dict(action=action, revision=revision or self.row()["revision"],
                      reason="личное основание", next_move="личное продолжение", **fields)
        args = dict(action="work", task_id=ROOT, work=chosen)
        with bound(ctx or self.owner, "coding_session", args, call):
            return agent.tool_coding_session(**args)

    def emit(self, *rows):
        for row in rows:
            events.emit(row["kind"], row["source"], row["payload"], dedup_key=row["dedup_key"])

    def input(self, run_id, messages, wakes=None):
        ref = self.manager.store_result(run_id, json.dumps(dict(messages=messages)),
            event_kind="model_input", call_id="input-1", name="input",
            metadata={"wake_keys_v1": list(wakes)} if wakes else {})
        self.manager.append_event(run_id, "model_started", call_id="input-1")
        self.manager.store_result(run_id, json.dumps({"text":"observed"}), event_kind="model_output",
                                  call_id="input-1", name="output")
        return ref

    def voice(self, seed, *args, **kwargs):
        run_id = run_context.current_run().run_id
        self.voices.append(run_id)
        self.input(run_id, [dict(role="user", content=seed)], agent._model_wake_keys())
        return ""

    def pump(self, selected=()):
        return ret.pump(self.base, self.manager, set(selected), agent.forge_event_turn,
                        agent.forge_wake_key)

    def record(self, uid=WORKER, revision="a"):
        fact = work_receipts.resolve(self.base, self.worker(uid, revision))
        self.wait(uid, "wait-" + uid)
        return work.observe(self.base, fact)

    def reserve(self):
        return ret.reserve(self.base, ROOT, self.manager, agent.forge_wake_key)

    def test_disabled_and_internal_start(self):
        with patch.dict("os.environ", PRAXIS_LINKED_WORK=""):
            self.assertIn("off", self.start())
            self.assertFalse(self.tasks.exists())
        forge.start("battery", target=str(self.source), isolation="direct")
        self.assertNotIn("linked_work", work.task(self.base, ROOT))
        self.assertIsNone(self.row())

    def test_start_receipt_distinguishes_return_from_promised_report(self):
        self.ctx = self.manager.create(self.ctx, 'durable')
        self.manager.transition(self.ctx.run_id, 'running')
        for promise in (False, True):
            args = dict(self.start_args, work=dict(self.start_args['work'], report_required=promise))
            # Each independent acceptance needs its own native call and root.
            tid = 'code-1234567' + str(int(promise))
            with patch.object(forge, '_id', return_value=tid), bound(self.ctx, 'coding_session', args, 'start-'+tid):
                result = agent.tool_coding_session(**args)
                receipt = json.loads(result.splitlines()[-1])
                self.assertIs(receipt['work']['report_required'], promise)
                self.assertIs(bool(work.read(self.base, tid).get('report')), promise)

    def test_origin_and_receipt_survive_group_and_later_private_decision(self):
        self.start()
        r = self.row()
        self.assertEqual([42], r["address"]["messages"])
        self.assertEqual((23, "-100222", 42, "group"), tuple(
            r["address"][k] for k in ("topic", "room", "reply_to", "scope")))
        self.assertFalse(work.admit(r, turn("-100999__topic__23")))
        self.assertFalse(work.admit(r, turn()))
        self.assertFalse(work.admit(r, turn("-100222__topic__24")))
        self.assertEqual("deferred", json.loads(self.choice("defer"))["phase"])
        self.assertNotIn("личное", self.start())
        self.assertEqual("", bridge.status(self.base, ROOT, self.ctx))
        self.assertIn("no linked work", self.choice("resume", ctx=self.ctx))
        self.assertEqual(r["address"], self.row()["address"])

    def test_explicit_action_not_an_untrusted_hint(self):
        self.assertIn("unbound", agent.tool_coding_session(**self.start_args))
        bad = dict(self.start_args, work=dict(self.start_args["work"], work_id="chosen-by-chat"))
        self.assertIn("explicit", self.start(args=bad))
        self.assertIsNone(self.row())

    def test_retry_after_task_commit_and_projection_failure(self):
        with patch.object(work, "_save", side_effect=OSError("disk")):
            self.assertIn("reconcile_from_task", self.start())
        self.assertIsNone(self.row())
        with patch.object(forge, "start", side_effect=AssertionError("duplicate start")):
            self.start()
            self.assertEqual(1, self.row()["revision"])
            self.assertIn("changed", self.start(args=dict(self.start_args, goal="changed")))

    def test_unknown_start_not_dispatched_again(self):
        with patch.object(forge, "start", side_effect=OSError("unknown")) as start:
            with self.assertRaises(OSError):
                self.start()
            self.assertIn("outcome unknown", self.start())
            self.assertEqual(1, start.call_count)

    def test_resumed_direct_requires_exact_original_block(self):
        block = dict(type="tool_use", name="coding_session", id="x", input=self.start_args)
        f = lambda blocks: bridge.direct_block(dict(blocks=blocks), "x", "coding_session", self.start_args)
        self.assertEqual(block, f([block]))
        for blocks in ([], [block, block], [dict(block, input={})], [dict(block, name="call")]):
            self.assertIsNone(f(blocks))

    def test_replay_cas_and_resume(self):
        self.start()
        a = self.choice("defer", revision=1)
        self.assertEqual(a, self.choice("defer", revision=1))
        self.assertIn("reused", self.choice("drop", revision=1))
        self.assertIn("stale", self.choice("resume", call="b", revision=1))
        self.assertIn("explicitly", self.choice("continue", call="c"))
        self.assertEqual("active", json.loads(self.choice("resume", call="d"))["phase"])

    def test_actual_worker_event_and_repair_return_once(self):
        self.start()
        event = self.worker()
        ack = json.loads(self.wait())
        self.assertEqual("forge_event", ack["route"])
        self.assertFalse(ack["timer_created"])
        self.assertEqual([], tasks.list_open())
        self.emit(event)
        self.assertEqual({event["dedup_key"]}, self.pump())
        r = self.row()
        self.assertEqual([], events.undelivered(ret.KINDS))
        self.assertFalse(r["waits"])
        self.assertEqual(1, len(self.voices))
        k, item = next(iter(r["results"].items()))
        self.assertEqual(self.voices[0], item["shown"]["run_id"])
        self.assertEqual(self.voices[0], item["settled"])
        self.assertFalse(item["decision"])
        self.assertEqual("ready", r["phase"])
        self.assertFalse(r["claim"])
        self.assertIn("one evidence", self.choice("finish", results=[k]))
        receipt = self.choice("finish", results=[k], checks=[dict(key=k, detail="сверено")])
        self.assertEqual("done", json.loads(receipt)["phase"])
        self.pump()
        self.assertEqual(1, len(self.voices))

    def test_paused_keeps_result_until_explicit_resume(self):
        self.start()
        event = self.worker()
        self.wait()
        self.choice("defer")
        self.emit(event)
        self.pump()
        self.assertEqual([], self.voices)
        self.assertEqual("deferred", self.row()["phase"])
        self.assertEqual(1, work.list_cards(self.base)[0]["pending_count"])
        self.choice("resume", call="resume")
        self.pump()
        self.assertEqual(1, len(self.voices))

    def test_missing_publication_repaired_from_expected_pair_and_late_event_deduped(self):
        self.start()
        event = self.worker()
        self.wait()
        self.pump()
        self.assertEqual(1, len(self.voices))
        self.emit(event)
        self.pump()
        self.assertEqual(1, len(self.voices))
        self.assertEqual([], events.undelivered(ret.KINDS))

    def test_no_fictitious_wait_with_disabled_channel(self):
        self.start()
        self.worker()
        with patch.dict("os.environ", PRAXIS_FORGE_EVENTS="0"):
            self.assertIn("disabled", self.wait())
            self.assertFalse(self.row()["waits"])

    def test_scheduled_child_still_owned_by_legacy(self):
        self.start()
        event = self.worker()
        with patch.object(tasks, "selected_forge_pairs", return_value={(ROOT, WORKER)}):
            self.assertIn("already owns", self.wait())
        self.wait()
        self.emit(event)
        self.pump({event["dedup_key"]})
        self.assertEqual([], self.voices)
        self.assertTrue(events.undelivered(ret.KINDS))

    def test_crash_after_reservation_and_late_result(self):
        self.start()
        self.record()
        claim = self.reserve()
        work.observe(self.base, work_receipts.resolve(self.base, self.worker("agent-aa002233")))
        self.pump()
        self.assertEqual([claim["run_id"]], self.voices)
        self.assertEqual(1, sum(bool(r["shown"]) for r in self.row()["results"].values()))
        self.pump()
        self.assertEqual(1, len(set(self.voices)))
        self.assertEqual(2, len(self.row()["results"]))

    def test_foreign_or_torn_manifest_does_not_redial(self):
        self.start()
        self.record()
        claim = self.reserve()
        path = self.manager.root / "2026-12" / claim["run_id"]
        path.mkdir(parents=True, exist_ok=True)
        self.pump()
        self.assertEqual([], self.voices)
        self.assertEqual("uncertain", self.row()["phase"])

    def test_panic_and_cancel_after_claim(self):
        self.start()
        self.record()
        self.reserve()
        (self.memory / ".panic").touch()
        self.pump()
        self.assertFalse(self.voices)
        self.choice("drop")
        (self.memory / ".panic").unlink()
        self.pump()
        self.assertFalse(self.voices)
        self.assertFalse(self.row()["claim"])

    def test_input_must_match_and_include_complete_bundle(self):
        self.start()
        event = self.worker()
        self.wait()
        self.emit(event)
        with patch.object(agent, "_voice", lambda *a, **kw: self.voice("missing bundle")):
            self.pump()
        self.assertEqual(1, len(self.voices))
        self.assertEqual("uncertain", self.row()["phase"])
        self.assertTrue(events.undelivered(ret.KINDS))
        self.pump()
        self.assertEqual(1, len(self.voices))

    def test_concurrent_dispatch_one_writer(self):
        self.start()
        self.record()
        began, stop = threading.Event(), threading.Event()
        def block(*a, **kw):
            began.set()
            self.assertTrue(stop.wait(5))
            return agent.forge_event_turn(*a, **kw)
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(ret.dispatch, self.base, ROOT, self.manager, agent.forge_wake_key, block)
            self.assertTrue(began.wait(3))
            try:
                self.assertFalse(ret.dispatch(self.base, ROOT, self.manager,
                                              agent.forge_wake_key, block))
            finally:
                stop.set()
            self.assertTrue(one.result())
        self.assertEqual(1, len(self.voices))

    def test_manual_poll_is_not_evidence_until_matching_model_response(self):
        self.start()
        event = self.worker()
        self.wait()
        self.manager.create(self.ctx, "fixture")
        self.manager.transition(self.ctx.run_id, "running")
        args = dict(action="poll", task_id=ROOT, agent_id=WORKER)
        with bound(
                self.ctx, "coding_agent", args, "poll"):
            text = agent.tool_coding_agent(**args)
        self.assertIn("linked-result:", text)
        ret.sync_polls(self.base, ROOT, self.manager)
        self.assertIsNone(next(iter(self.row()["results"].values()))["shown"])
        self.input(self.ctx.run_id, [{"role": "user", "content": [
            dict(type="tool_result", tool_use_id="poll", content=text)]}])
        self.emit(event)
        self.pump()
        self.assertEqual([], self.voices)
        self.assertEqual(self.ctx.run_id, next(iter(self.row()["results"].values()))["settled"])
        self.assertFalse(events.undelivered(ret.KINDS))

    def test_contradiction_holds_both_proofs(self):
        self.start()
        first = self.record()["fact"]
        conflict = dict(first, key="f"*64, result_sha="b"*64)
        work.observe(self.base, conflict)
        self.pump()
        self.assertFalse(self.voices)
        self.assertEqual(2, len(self.row()["results"]))
        self.assertEqual("uncertain", self.row()["phase"])


    def test_late_event_after_foreground_review_status_does_not_repeat(self):
        from test_work_receipts_1612 import ReceiptTest, CHILD, RID
        self.start()
        self.root, self.child = self.tasks / ROOT, self.tasks / CHILD
        self.review = self.root / "reviews" / RID
        event = ReceiptTest.review_event(self)
        self.manager.create(self.owner, "personal")
        self.manager.transition(self.owner.run_id, "running")
        args = dict(action="status", task_id=ROOT, review_id=RID)
        with bound(
                self.owner, "coding_review", args, "seen"):
            out = agent.tool_coding_review(**args)
        self.assertIn("linked-result:", out)
        self.input(self.owner.run_id, [dict(role="tool", tool_call_id="seen", content=out)])
        self.emit(event)
        self.pump()
        self.assertFalse(self.voices)
        self.assertFalse(events.undelivered(ret.KINDS))
        key = next(iter(self.row()["results"]))
        self.assertIn("cannot prove", self.choice("finish", results=[key],
                                                  checks=[dict(key=key, detail="нет")]))
        self.assertEqual("active", self.row()["phase"])

    def test_reviewer_wait_is_for_whole_review_not_first_critic(self):
        from test_work_receipts_1612 import ReceiptTest, CHILD, RID, CRITICS
        self.start()
        self.root, self.child = self.tasks / ROOT, self.tasks / CHILD
        self.review = self.root / "reviews" / RID
        event = ReceiptTest.review_event(self)
        args = dict(kind="wake", goal="проверка", after_forge_task=CHILD,
                    after_forge_agent=CRITICS[1])
        with bound(self.ctx, "remind_self", args, "after"):
            receipt = json.loads(agent.tool_remind_self(**args))
        self.assertEqual(ROOT, receipt["root_id"])
        self.emit(event)
        self.pump()
        self.assertEqual(1, len(self.voices))
        self.assertEqual({}, self.row()["waits"])
        self.assertEqual("review", next(iter(self.row()["results"].values()))["fact"]["kind"])

    def test_forge_pause_is_a_fence_without_an_implicit_work_decision(self):
        self.start()
        event = self.worker()
        self.wait()
        self.emit(event)
        path = self.tasks / ROOT / "control.json"
        save(path, {"action": "pause"})
        self.pump()
        self.assertEqual([], self.voices)
        self.assertTrue(events.undelivered(ret.KINDS))
        save(path, {"action": "resume"})
        self.pump()
        self.assertEqual(1, len(self.voices))

    def test_source_run_and_new_work_are_not_competing(self):
        self.ctx = self.manager.create(self.ctx, "origin")
        self.manager.transition(self.ctx.run_id, "running")
        self.start()
        event = self.worker()
        self.wait()
        self.emit(event)
        self.manager.transition(self.ctx.run_id, "paused")
        self.pump()
        self.assertFalse(self.voices)
        self.manager.resume(self.ctx.run_id, actor="fixture")
        self.manager.transition(self.ctx.run_id, "done")
        self.pump()
        self.assertEqual(1, len(self.voices))

    def test_known_run_is_resumed_by_its_owner_only(self):
        self.start()
        self.record()
        claim = self.reserve()
        run = run_context.RunContext.create(run_id=claim["run_id"], goal=claim["goal"],
              kind="task_window", principal_id="praxis:self", scope="owner")
        self.manager.create(run, "saved")
        self.manager.transition(run.run_id, "running")
        self.input(run.run_id, [{"role": "user", "content": ret.MARK + claim["bundle"]}],
                   claim["wakes"])
        self.manager.transition(run.run_id, "paused")
        self.pump()
        self.assertFalse(self.voices)
        self.assertIn("another run", self.choice("continue"))
        self.manager.resume(run.run_id, actor="fixture")
        self.manager.transition(run.run_id, "done")
        self.pump()
        self.assertFalse(self.voices)
        self.assertEqual(run.run_id, next(iter(self.row()["results"].values()))["settled"])

    def test_wrong_private_manifest_cannot_take_ownership(self):
        self.start()
        self.record()
        claim = self.reserve()
        run = run_context.RunContext.create(run_id=claim["run_id"], goal=claim["goal"],
              kind="task_window", principal_id="praxis:self", scope="owner", delivery_chat_id="999")
        self.manager.create(run, "other")
        self.pump()
        self.assertFalse(self.voices)
        self.assertEqual("uncertain", self.row()["phase"])

    def test_unverified_receipt_does_not_finish_after_file_changed(self):
        self.start()
        event = self.worker()
        self.wait()
        self.emit(event)
        self.pump()
        k = next(iter(self.row()["results"]))
        self.worker(revision="b")
        self.assertIn("version changed", self.choice("finish", results=[k],
                                                     checks=[dict(key=k, detail="старый")]))
        self.assertEqual("ready", self.row()["phase"])

    def test_special_line_separators_round_trip_as_data(self):
        goal = "пример\u0085---\u2028x:\u2029ж"
        self.start(args=dict(self.start_args, goal=goal))
        self.assertEqual(goal, self.row()["goal"])

    def test_ordinary_deadline_not_absorbed(self):
        self.start()
        self.worker()
        args = dict(kind="wake", goal="к сроку", when="in 1h")
        with bound(self.ctx, "remind_self", args, "clock"):
            agent.tool_remind_self(**args)
        self.assertEqual(1, len(tasks.list_open()))
        self.assertFalse(self.row()["waits"])


    def test_overview_is_private_and_reading_it_does_not_advance_work(self):
        self.start()
        self.record()
        self.pump()
        before = self.row()
        self.assertTrue(before["unresolved_since"])
        self.assertEqual("", bridge.agenda(self.base, self.ctx))
        with run_context.bind_run(self.owner):
            shown = agent.tool_my_agenda()
        self.assertIn("Частный обзор", shown)
        self.assertIn(before["id"], shown)
        self.assertEqual(before, self.row())

    def test_prior_call_does_not_install_a_cross_room_wait(self):
        self.start()
        self.worker()
        alien = turn("-100999__topic__23")
        args = dict(kind="wake", goal="тот же номер", after_forge_task=ROOT, after_forge_agent=WORKER)
        with bound(alien, "remind_self", args, "cross"):
            out = agent.tool_remind_self(**args)
        self.assertNotIn("linked-", out)
        self.assertFalse(self.row()["waits"])

    def test_distinct_starts_keep_their_own_receipts_and_do_not_steal_ordinary_cards(self):
        self.start()
        first = self.row()
        for i in (2, 3):
            other = f"code-{i:08x}"
            args = dict(self.start_args, goal=f"Дело {i}")
            with patch.object(forge, "_id", return_value=other), bound(self.ctx, "coding_session", args, str(i)):
                self.assertIn(other, agent.tool_coding_session(**args))
                self.assertIn(other, agent.tool_coding_session(**args))
            self.assertEqual(1, work.read(self.base, other)["revision"])
        self.assertEqual(3, len(work.list_cards(self.base)))
        self.assertEqual(first, self.row())
        self.choice("defer")
        self.assertEqual("active", work.read(self.base, other)["phase"])
        with patch.object(work.work_store, "BASE", self.base):
            self.assertIsNone(work.work_store.for_run(self.ctx.run_id))

    def test_reuse_legacy_intent_without_rewriting_it(self):
        self.start()
        base = self.memory / "work/linked"
        slot = base / ".pilot-start"
        entry = next((slot / "calls").glob("*/intent.json"))
        data = entry.read_bytes()
        entry.replace(slot / "intent.json")
        original = (base / ROOT / "TASK.md").read_bytes()
        other = "code-12121212"
        with patch.object(forge, "_id", return_value=other):
            self.assertIn(other, self.start(ctx=turn("-100999__topic__23")))
        with patch.object(forge, "start", side_effect=AssertionError("duplicate")):
            self.assertIn(ROOT, self.start())
            self.assertIn("changed", self.start(args=dict(self.start_args, goal="other")))
        self.assertEqual(original, (base / ROOT / "TASK.md").read_bytes())
        self.assertEqual(data, (slot / "intent.json").read_bytes())
        self.assertEqual(2, len(work.roots(self.base)))

    def test_unknown_call_cannot_consume_or_replay_another_start(self):
        with patch.object(forge, "start", side_effect=OSError("unknown")), self.assertRaises(OSError):
            self.start()
        self.assertIn(ROOT, self.start(ctx=turn()))
        self.assertIn("outcome unknown", self.start())
        self.assertEqual([ROOT], work.roots(self.base))

    def test_legacy_refusal_and_new_refusal_do_not_leak_to_other_calls(self):
        slot = self.memory / "work/linked/.pilot-start"
        origin = work._identity(execution(self.ctx, "coding_session", self.start_args, "open"),
                                self.ctx, "coding_session", self.start_args)
        save(slot / "intent.json", origin)
        save(slot / "refused.json", {"response": "prior"})
        self.assertEqual("prior", self.start())
        ctx = turn()
        with patch.object(forge, "start", return_value="new") as start:
            self.assertEqual("new", self.start(ctx=ctx))
            self.assertEqual("new", self.start(ctx=ctx))
            self.assertEqual(1, start.call_count)
        self.assertIn(ROOT, self.start(ctx=turn()))
        self.assertEqual("prior", self.start())

    def test_missing_intent_does_not_duplicate_stamped_task(self):
        self.start()
        next((self.memory / "work/linked/.pilot-start/calls").glob("*/intent.json")).unlink()
        with patch.object(forge, "start", side_effect=AssertionError("duplicate")):
            self.assertIn(ROOT, self.start())

    def test_lost_task_write_does_not_ack_event(self):
        self.start()
        event = self.worker()
        self.wait()
        self.emit(event)
        with patch.object(work, "_save", side_effect=OSError("full")):
            self.assertEqual({event["dedup_key"]}, self.pump())
        self.assertTrue(events.undelivered(ret.KINDS))
        self.assertFalse(self.voices)
        self.pump()
        self.assertEqual(1, len(self.voices))
        self.assertFalse(events.undelivered(ret.KINDS))
