"""Real disk cards, publication pump, durable inputs and group barriers. Only model and wire are scripted."""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pytest

import agent
from core import events
import forge
import run_manager
import tasks
import work_bridge
import work_lifecycle as work
import work_receipts
import work_return as ret
from test_work_lifecycle_1612 import bound, turn
from test_work_pump_1612 import ROOT, OTHER, _root, _tick, _write, _publish, pump
import test_work_continuation_1912 as cont


def member(n, root=ROOT):
    return dict(task_id=root, agent_id=f"agent-{n:08x}")


def request(n, root=ROOT):
    m = member(n, root)
    _write(forge.TASKS_DIR / root / "agents" / m["agent_id"] / "request.json",
           dict(task_id=root, id=m["agent_id"], role="worker", created="2026-12-16T00:01:00Z", root="/offline"))
    return m


def register(ctx, members, call="join", **kw):
    args = dict(kind="wake", goal="compare both results", after_forge_members=members) | kw
    with bound(ctx, "remind_self", args, call):
        return agent.tool_remind_self(**args)


def card(root=ROOT):
    return work.read(agent.BASE, root)


def claims(root=ROOT):
    return [e for e in card(root)["history"] if e["action"] == "reserve"]


def choose(ctx, action, **fields):
    choice = dict(action=action, reason="inspect", next_move="review", revision=card()["revision"], **fields)
    args = dict(action="work", task_id=ROOT, work=choice)
    with bound(ctx, "coding_session", args, action + str(choice["revision"])):
        return agent.tool_coding_session(**args)


class Barrier(unittest.TestCase):
    def setUp(self):
        self.patch = self.enterContext(pytest.MonkeyPatch.context())
        self.calls = pump.__wrapped__(Path(self.enterContext(TemporaryDirectory())), self.patch)
        self.patch.setenv("PRAXIS_WORK_LOOP", "off")
        self.patch.setattr(tasks, "add", self.fail_timer)
        self.patch.setattr(ret, "_SUPPLIED", {})
        self.patch.setattr(ret, "_next_scan", {})
        self.owner = turn(None)
        work.materialize(agent.BASE, ROOT)
        self.path = work._location(agent.BASE, ROOT) / "TASK.md"

    def fail_timer(self, *a, **kw):
        self.fail("a barrier must not create a timer")

    def wait(self, numbers=(11, 12), root=ROOT, call="join"):
        receipt = json.loads(register(self.owner, [request(n, root) for n in numbers], call))
        self.assertFalse(receipt["timer_created"])
        self.assertEqual(sorted(set(receipt["targets"])), receipt["targets"])
        return receipt

    def restart(self):
        self.patch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
        self.patch.setattr(ret, "_next_scan", {})
        self.patch.setattr(ret, "_SUPPLIED", {})

    def complete(self, order):
        receipt = self.wait(sorted(order))
        facts = {}
        for n in order:
            _, fact = _publish(ROOT, n)
            facts[fact["target"]] = fact["key"]
            _tick()
            if len(facts) < len(order):
                self.assertEqual((self.calls, claims()), ([], []))
                self.assertTrue(all(i["muted"] and i["expected"] for i in card()["results"].values()))
                self.assertIsNone(card()["return_barrier"]["ready_revision"])
        (rid, wakes, frame), = self.calls
        claim, = claims()
        keys = [facts[t] for t in receipt["targets"]]
        self.assertEqual(keys, claim["keys"])
        self.assertEqual(len(wakes), len(keys))
        row = card()
        ready = row["return_barrier"]["ready_revision"]
        self.assertEqual(row["history"][ready-1]["action"], "result")
        self.assertEqual(row["history"][ready-1]["ready_keys"], keys)
        self.assertEqual([e["revision"] for e in row["history"] if e.get("ready_barrier")], [ready])
        self.assertEqual(len(cont._inputs(rid)), 1)
        bundle = json.loads(cont._finished_claim(row, rid)["bundle"])
        self.assertEqual((bundle["barrier_id"], bundle["ready_revision"], bundle["barrier_goal"]),
                         (receipt["barrier_id"], ready, receipt["wait_goal"]))
        self.assertIn(receipt["barrier_id"], frame)
        self.assertEqual(bundle["barrier_targets"], sorted(facts))
        self.assertEqual(bundle["keys"], keys)
        for k in keys:
            self.assertIn(k, frame)
            self.assertEqual(row["results"][k]["settled"], rid)
            self.assertFalse(row["results"][k]["decision"])
            self.assertTrue(ret.presentation_valid(agent._runs(), row, k))
        self.restart()
        _tick()
        self.assertEqual((len(self.calls), len(claims())), (1, 1))
        return bundle

    def test_01_two(self):
        bundle = self.complete([11, 12])
        print("GREEN-CONTROL " + json.dumps(dict(runs=[0, 1, 1], claims=len(claims()),
              inputs=len(cont._inputs(bundle["run_id"])), targets=bundle["barrier_targets"], keys=bundle["keys"])))

    def test_02_reverse(self):
        bundle = self.complete([12, 11])
        print("GREEN-REVERSE " + json.dumps(dict(targets=bundle["barrier_targets"], keys=bundle["keys"])))

    def test_03_three(self):
        self.complete([13, 11, 12])

    def test_03_four(self):
        self.complete([14, 12, 13, 11])

    def test_04_duplicate(self):
        self.complete([11, 12])
        for n in (11, 12):
            _publish(ROOT, n)
        _tick()
        self.assertEqual((len(card()["results"]), len(self.calls), len(claims())), (2, 1, 1))

    def test_05_already_received(self):
        _, a = _publish(ROOT, 11)
        _tick()
        before = card()["revision"]
        r = self.wait()
        self.assertEqual((before+1, [a["target"]], "pending"), (r["revision"], r["received"], r["state"]))
        self.assertEqual(len(card()["waits"]), 1)
        _tick()
        self.assertFalse(self.calls)
        _publish(ROOT, 12)
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(claims()[0]["keys"]), 2)

    def test_06_same_run(self):
        b = self.wait()
        _publish(ROOT, 11)
        _publish(ROOT, 33, awaited=True)

        def finish(m):
            _publish(ROOT, 12)
            return cont._status()

        model = cont._Model(finish, lambda m: cont._say("Compared."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        one, two = model.requests
        cont._same_prefix(one, two)
        self.assertNotIn(b["barrier_id"], json.dumps(one["messages"]))
        line, = cont._supplements_in(two["messages"])
        self.assertIn(b["barrier_id"], line)
        saved = cont._finished_claim(card(), one["run_id"])
        part, = saved["supplements"]
        self.assertEqual(len(part["keys"]), 2)
        self.assertNotEqual(part["proof"], saved["proof"])
        for k in part["keys"]:
            self.assertEqual(card()["results"][k]["shown"], part["proof"])
        _tick()
        self.assertEqual((len(model.requests), len(claims())), (2, 1))

    def test_07_named_pause(self):
        bid = self.wait()["barrier_id"]
        d = json.loads(choose(self.owner, "defer", resume_barrier=bid))
        self.assertEqual(bid, d["resume_barrier"])
        _publish(ROOT, 11)
        _, outside = _publish(ROOT, 33, awaited=True)
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(work.view(card())["condition_state"], "pending")
        _publish(ROOT, 12)
        _tick()
        self.assertEqual(work.view(card())["condition_state"], "met")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn(outside["key"], claims()[0]["keys"])
        self.assertTrue(card()["results"][outside["key"]]["muted"])
        self.assertEqual(work.last_decision(card())["resume_barrier"], bid)

    def test_08_unnamed_pause(self):
        self.wait()
        self.assertEqual(json.loads(choose(self.owner, "defer"))["phase"], "deferred")
        _publish(ROOT, 11)
        _publish(ROOT, 12)
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(card()["author_phase"], "deferred")
        self.assertEqual(work.view(card())["return_barrier"]["state"], "ready")
        self.assertEqual(json.loads(choose(self.owner, "resume"))["phase"], "ready")
        self.restart()
        _tick()
        self.assertEqual(len(self.calls), 1)

    def absent_supervisor(self):
        # A fictitious worker must not depend on other shards' /proc churn.
        # Model an extinct supervisor and its *separate* custody proof. On Windows a
        # dead PID alone cannot release a Job. Only the synthetic group supplies it.
        ended = forge._writer_ended
        def extinct(directory):
            req = forge._read_json(directory / 'request.json') or {}
            if req.get('supervisor_pid') == 99999999:
                return forge._group_live_members(99999999) is False
            return ended(directory)
        self.patch.setattr(forge, '_writer_ended', extinct)
        alive, members = forge._pid_alive, forge._group_live_members
        self.patch.setattr(forge, '_pid_alive', lambda pid, *a, **kw:
                           False if pid == 99999999 else alive(pid, *a, **kw))
        self.patch.setattr(forge, '_group_live_members', lambda pid:
                           False if pid == 99999999 else members(pid))

    def test_09_failed_and_lost(self):
        self.absent_supervisor()
        bid = self.wait((11, 12, 13))["barrier_id"]
        self.assertIn(bid, choose(self.owner, "defer", resume_barrier=bid))
        _, failed = _publish(ROOT, 11, status="error")
        _publish(ROOT, 12)
        event, _ = _publish(ROOT, 13, status="lost")
        _tick()
        self.assertFalse(self.calls)
        uid = member(13)["agent_id"]
        path = forge.TASKS_DIR / ROOT / "agents" / uid / "request.json"
        _write(path, dict(json.loads(path.read_bytes()), supervisor_pid=99999999,
                          supervisor_started_at="2026-12-16T00:01:00Z"))
        loss = ret.confirmed_loss(agent.BASE, event)
        self.assertTrue(loss)
        _tick()
        self.assertEqual(len(self.calls), 1)
        keys = claims()[0]["keys"]
        bundle = json.loads(cont._finished_claim(card(), self.calls[0][0])["bundle"])
        # On an inconclusive second observation we must reject the entire
        # evidence set before evaluating any individual criterion.
        members = forge._group_live_members
        with patch.object(forge, '_group_live_members', side_effect=lambda pid:
                          None if pid == 99999999 else members(pid)):
            self.assertIn('result version changed', choose(self.owner, 'finish', results=keys,
                          checks=[dict(key=failed['key'], detail='cannot prove success')]))
        for fact, state in ((failed, "failed"), (loss, "lost")):
            outcome = bundle["outcomes"][keys.index(fact["key"])]
            self.assertEqual(outcome["execution"], state)
            self.assertFalse(outcome["can_prove_criterion"])
            self.assertIn("failed evidence", choose(self.owner, "finish", results=keys,
                          checks=[dict(key=fact["key"], detail="cannot prove success")]))

    def test_10_cancelled(self):
        bid = self.wait()["barrier_id"]
        self.assertIn(bid, choose(self.owner, "defer", resume_barrier=bid))
        _publish(ROOT, 11, status="stopped")
        _publish(ROOT, 12)
        _tick()
        self.restart()
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(card()["author_phase"], "deferred")
        self.assertEqual(work.view(card())["condition_state"], "cancelled")
        self.assertEqual(work.view(card())["return_barrier"]["state"], "cancelled")
        self.assertEqual(json.loads(choose(self.owner, "resume"))["action"], "resume")

    def ready(self):
        self.wait()
        for n in (11, 12):
            e, f = _publish(ROOT, n)
            work.observe(agent.BASE, f, publication=e["id"], wake=agent.forge_wake_key(e))
        self.assertEqual(work.view(card())["return_barrier"]["state"], "ready")
        self.assertFalse(self.calls)

    def reserve(self):
        return ret.reserve(agent.BASE, ROOT, agent._runs(), agent.forge_wake_key)

    def test_11_bytes_before_start(self):
        self.ready()
        claim = self.reserve()
        path = forge.TASKS_DIR / ROOT / "agents" / member(11)["agent_id"] / "result.json"
        path.write_bytes(path.read_bytes() + b"\n")
        self.assertEqual(work.view(card(), base=agent.BASE)["return_barrier"]["state"], "needs_reconciliation")
        _tick()
        self.assertIsNone(ret._dir_state(agent._runs(), claim["run_id"]))
        self.assertEqual(card()["delivery_state"], "needs_reconciliation")
        self.assertFalse(self.calls)

    def test_11_bytes_before_provider(self):
        self.ready()
        original = ret.before_model
        touched = []

        def change(*args, **kw):
            file = forge.TASKS_DIR / ROOT / "agents" / member(12)["agent_id"] / "result.json"
            file.write_bytes(b"{}")
            touched.append(True)
            return original(*args, **kw)

        with patch.object(ret, "before_model", change):
            _tick()
        self.assertEqual(touched, [True])
        self.assertFalse(self.calls)
        self.assertTrue(card()["reconciliation"])

    def test_12_conflicting_results(self):
        self.ready()
        row = card()
        ready = row["return_barrier"]["ready_revision"]
        frozen = row["history"][ready-1]["ready_keys"]
        unit = forge.TASKS_DIR / ROOT / "agents" / member(11)["agent_id"]
        result, checkpoint = unit / "result.json", unit / "checkpoint.json"
        sha = _write(result, dict(json.loads(result.read_bytes()), result="changed"))
        _write(checkpoint, dict(json.loads(checkpoint.read_bytes()), result_sha256=sha))
        new = work_receipts.recover(agent.BASE, ROOT, member(11)["agent_id"])
        self.assertTrue(new["terminal"])
        work.observe(agent.BASE, new)
        self.assertEqual(len(card()["results"]), 3)
        self.assertEqual(work.view(card())["return_barrier"]["state"], "needs_reconciliation")
        self.assertIn("[work]", choose(self.owner, "reconcile", results=[new["key"]]))
        _tick()
        self.assertEqual(card()["history"][ready-1]["ready_keys"], frozen)
        self.assertFalse(self.calls)

    def test_13_unknown_missing_then_repair(self):
        self.wait()
        _publish(ROOT, 11)
        _publish(ROOT, 12, status="lost")
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(len(card()["waits"]), 1)
        self.assertIsNone(card()["return_barrier"]["ready_revision"])
        _, f = _publish(ROOT, 12)
        self.restart()
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertIn(f["key"], claims()[0]["keys"])

    def test_13_quiet(self):
        self.wait()
        _publish(ROOT, 11, quiet=True)
        _publish(ROOT, 12)
        _tick()
        self.assertEqual(len(card()["results"]), 2)
        self.assertTrue(all(i["muted"] for i in card()["results"].values()))
        self.assertFalse(self.calls)

    def test_14_controls(self):
        self.ready()
        for control in ("stop", "pause", "panic", "autonomy", "events", "pilot", "authority"):
            with self.subTest(control=control), self.patch.context() as p:
                path = None
                if control in ("stop", "pause"):
                    path = forge.TASKS_DIR / ROOT / "control.json"
                    _write(path, dict(action=control))
                elif control in ("panic", "autonomy"):
                    path = agent.BASE / "memory" / (".panic" if control == "panic" else ".control/autonomy-paused.json")
                    _write(path, {"active": True})
                elif control == "authority":
                    path = forge.TASKS_DIR / ROOT / "task.json"
                    original = path.read_bytes()
                    _root(ROOT, linked=True)
                else:
                    p.setenv("PRAXIS_FORGE_EVENTS" if control == "events" else "PRAXIS_LINKED_WORK", "off")
                _tick()
                self.assertEqual((self.calls, claims()), ([], []))
                if control == "authority":
                    path.write_bytes(original)
                elif path:
                    path.unlink()
        self.restart()
        _tick()
        _tick()
        self.assertEqual((len(self.calls), len(claims())), (1, 1))

    def test_16_single_resume_on(self):
        req = request(11)
        args = dict(kind="wake", goal="one", after_forge_task=ROOT, after_forge_agent=req["agent_id"])
        with bound(self.owner, "remind_self", args, "single"):
            receipt = json.loads(agent.tool_remind_self(**args))
        decision = json.loads(choose(self.owner, "defer", resume_on=receipt["target"]))
        self.assertNotIn("resume_barrier", decision)
        _publish(ROOT, 11)
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(work.view(card())["condition_state"], "met")

    def test_17_old_card(self):
        original = self.path.read_bytes()
        self.assertNotIn(b"return_barrier", original)
        self.assertIsNone(card()["return_barrier"])
        self.assertIsNone(work.view(card())["return_barrier"])
        self.assertNotIn("Все результаты", work_bridge.agenda(agent.BASE, self.owner))
        self.assertEqual(original, self.path.read_bytes())

    def test_18_atomic_before_after_replace(self):
        members = [request(11), request(12)]
        before = self.path.read_bytes()
        write = run_manager._atomic_bytes
        for after in (False, True):
            def crash(p, data):
                self.assertEqual(p, self.path)
                if after:
                    write(p, data)
                raise cont.Crash

            with patch.object(run_manager, "_atomic_bytes", crash), self.assertRaises(cont.Crash):
                register(self.owner, members)
            self.restart()
            if not after:
                self.assertEqual(before, self.path.read_bytes())
                self.assertFalse(card()["waits"] or card()["return_barrier"])
        row = card()
        self.assertEqual(row["revision"], 2)
        self.assertEqual(len(row["waits"]), 2)
        self.assertEqual(len(row["calls"]), 1)
        self.assertEqual({i["barrier_id"] for i in row["waits"].values()}, {row["return_barrier"]["id"]})
        self.assertEqual(json.loads(register(self.owner, members)), next(iter(row["calls"].values()))["receipt"])
        self.assertEqual(card(), row)

    def test_19_after_ready(self):
        self.ready()
        self.restart()
        _tick()
        _tick()
        self.assertEqual((len(self.calls), len(claims()), len(claims()[0]["keys"])), (1, 1, 2))

    def test_19_after_reservation(self):
        self.ready()
        claim = self.reserve()
        self.assertEqual(work.view(card())["return_barrier"]["state"], "reserved")
        self.restart()
        self.assertEqual(claim, self.reserve())
        _tick()
        self.assertEqual(len(claims()), 1)
        self.assertEqual([c[0] for c in self.calls], [claim["run_id"]])
        self.assertEqual({i["settled"] for i in card()["results"].values()}, {claim["run_id"]})

    def test_20_uncertain_model_request(self):
        # Exercise an exhausted route: the edition parks transient requests for road recovery first.
        import run_patience
        self.patch.setattr(run_patience, 'next_road_attempt', lambda _: run_patience.ROAD_RETRY_LIMIT)
        self.ready()
        def lose_response(m):
            raise TimeoutError("unknown response")
        model = cont._Model(lose_response)
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        self.restart()
        _tick()
        rid = model.requests[0]["run_id"]
        self.assertEqual(len(cont._inputs(rid)), 1)
        self.assertIn("model_started", [e["kind"] for e in agent._runs().iter_events(rid, strict=True)])
        self.assertEqual((len(model.requests), len(claims())), (1, 1))
        self.assertEqual(card()["claim"]["run_id"], rid)
        self.assertFalse(any(i["shown"] for i in card()["results"].values()))
        self.assertEqual(card()["delivery_state"], "needs_reconciliation")
        self.assertIn("[work]", choose(self.owner, "reconcile"))

    def test_21_invalid_members_and_fields(self):
        _root(OTHER, linked=True)
        other = request(15, OTHER)
        a, b = request(11), request(12)
        original = self.path.read_bytes()
        for members in ([a], [a]*5, [a, b, request(13), request(14), request(15)], [a, a],
                        [a, other], [a, member(42)], [a, dict(b, bad=True)],
                        [a, dict(b, agent_id="review-0123456789abcdef")], [a, 12], "bad"):
            self.assertIn("[work]", register(self.owner, members))
        for key in ("when", "work_id", "after_run", "target", "focus_note_id",
                    "after_forge_agent", "after_forge_task", "kind"):
            self.assertIn("[work]", register(self.owner, [a, b], **{key: "message"}))
        self.assertIn("[work]", register(turn(), [a, b]))
        from dataclasses import replace
        self.assertIn("[work]", register(replace(self.owner, origin_chat_id="42"), [a, b]))
        args = dict(kind="wake", goal="join", after_forge_members=[a, b])
        with bound(self.owner, "remind_self", args, "indirect"):
            fake = dict(agent.current_tool_execution(), model_request=dict(tool="call", args=args))
            token = agent._TOOL_EXECUTION.set(fake)
            try:
                self.assertIn("[work]", agent.tool_remind_self(**args))
            finally:
                agent._TOOL_EXECUTION.reset(token)
        self.assertEqual(original, self.path.read_bytes())
        self.assertIsNone(card(OTHER))
        self.assertFalse(tasks.list_open())

    def test_21_presented_decided(self):
        _, fact = _publish(ROOT, 11, awaited=True)
        _tick()
        members = [member(11), request(12)]
        for decision in (False, True):
            if decision:
                self.assertIn("continue", choose(self.owner, "continue", results=[fact["key"]]))
                self.assertTrue(card()["results"][fact["key"]]["decision"])
            self.assertTrue(card()["results"][fact["key"]]["shown"])
            original = self.path.read_bytes()
            self.assertIn("[work]", register(self.owner, members))
            self.assertEqual(original, self.path.read_bytes())

    def test_22_replay_and_conflict(self):
        a, b, c = request(11), request(12), request(13)
        receipt = register(self.owner, [a, b])
        bid = json.loads(receipt)["barrier_id"]
        _publish(ROOT, 11)
        _tick()
        original = self.path.read_bytes()
        for call in ("join", "different"):
            self.assertIn("[work]", register(self.owner, [a, c], call))
        self.assertEqual(register(self.owner, [a, b]), receipt)
        target = next(iter(card()["waits"]))
        for action, fields in (("defer", dict(resume_on=target, resume_barrier=bid)),
                               ("defer", dict(resume_barrier="wrong")), ("defer", dict(resume_on=target)),
                               ("continue", dict(resume_barrier=bid))):
            self.assertIn("[work]", choose(self.owner, action, **fields))
        args = dict(kind="wake", goal="overwrite", after_forge_task=ROOT, after_forge_agent=a["agent_id"])
        with bound(self.owner, "remind_self", args, "single"):
            self.assertIn("[work]", agent.tool_remind_self(**args))
        self.assertEqual(original, self.path.read_bytes())

    def test_23_independent_roots(self):
        _root(OTHER, linked=True)
        work.materialize(agent.BASE, OTHER)
        ids = [self.wait(root=root, call=root)["barrier_id"] for root in (ROOT, OTHER)]
        self.assertNotEqual(*ids)
        _publish(ROOT, 11)
        _publish(OTHER, 12)
        _tick()
        self.assertFalse(self.calls)
        for root, n in ((OTHER, 11), (ROOT, 12)):
            _publish(root, n)
            _tick()
            self.assertEqual(len(claims(root)), 1)
            rid, _, frame = self.calls[-1]
            bundle = json.loads(cont._finished_claim(card(root), rid)["bundle"])
            self.assertEqual(bundle["root"], root)
            self.assertEqual(set(bundle["keys"]), set(card(root)["results"]))
            self.assertNotIn(next(b for b in ids if b != bundle["barrier_id"]), frame)
            self.assertNotIn("address", bundle)
        self.assertEqual(len(self.calls), 2)

    def test_24_idle_agenda(self):
        b = self.wait()
        choose(self.owner, "defer", resume_barrier=b["barrier_id"])
        _, a = _publish(ROOT, 11)
        _tick()
        original = self.path.read_bytes()
        for _ in range(3):
            self.restart()
            _tick()
            text = work_bridge.agenda(agent.BASE, self.owner)
            self.assertIn("1/2", text)
            self.assertIn(b["barrier_id"], text)
            data = json.loads(text.splitlines()[-1])["linked"][0]["return_barrier"]
            self.assertEqual(data["received"], [a["target"]])
            self.assertEqual(data["outcomes"][0]["execution"], "succeeded")
            self.assertTrue(data["selected"])
            self.assertEqual(len(data["missing"]), 1)
        self.assertEqual(original, self.path.read_bytes())
        self.assertFalse(self.calls or claims() or tasks.list_open())

    def test_13_provisional_review_is_pending(self):
        import test_return_edges_1712 as edges
        import test_work_receipts_1612 as fx
        case = edges.Edges("test_review_unknown_needs_matching_publication")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        e, _ = case._aggregate("unknown")
        h.emit(h.worker())
        self.assertFalse(work_receipts.resolve(h.base, e)["terminal"])
        pair = [dict(task_id=fx.CHILD, agent_id=fx.CRITICS[0]), dict(task_id=fx.ROOT, agent_id=fx.WORKER)]
        receipt = json.loads(register(h.owner, pair))
        h.pump()
        self.assertFalse(h.voices)
        self.assertIsNone(h.row()["return_barrier"]["ready_revision"])
        self.assertEqual(len(h.row()["waits"]), 1)
        self.assertTrue(set(h.row()["waits"]) < set(receipt["targets"]))
        self.assertTrue(next(iter(h.row()["results"].values()))["muted"])

    def test_03_worker_review_and_verification(self):
        import test_work_revision_1612 as revision
        import test_work_receipts_1612 as fx
        case = revision.Acceptance("test_f1_verification_changed_after_reservation")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        fx.ReceiptTest.verification(h)
        h.emit(h.worker())
        critics = [dict(task_id=fx.CHILD, agent_id=uid) for uid in fx.CRITICS]
        self.assertIn("[work]", register(h.owner, critics))
        members = [critics[1], dict(task_id=fx.ROOT, agent_id=fx.WORKER),
                   dict(task_id=fx.STAND, agent_id=fx.VID)]
        r = json.loads(register(h.owner, members))
        self.assertEqual(len(h.row()["waits"]), 3)
        h.pump()
        h.pump()
        self.assertEqual(len(h.voices), 1)
        row = h.row()
        facts = {i["fact"]["kind"]: i["fact"] for i in row["results"].values()}
        self.assertEqual(set(facts), {"worker", "review", "verify"})
        self.assertEqual(facts["review"]["members"], fx.CRITICS)
        self.assertEqual(facts["review"]["review_id"], fx.RID)
        self.assertEqual(facts["verify"]["verification_id"], fx.VID)
        self.assertEqual(r["targets"], sorted(f["target"] for f in facts.values()))
        self.assertTrue(all(i["settled"] == h.voices[0] for i in row["results"].values()))

    def test_bound_report_after_presented_verification_exit_needs_own_poll(self):
        import test_work_revision_1612 as revision
        import test_work_receipts_1612 as fx
        case = revision.Acceptance("test_f1_verification_changed_after_reservation")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        fx.ReceiptTest.verification(h)
        folder = h.review / "verification"
        copy_path = folder / "evidence/report.json"
        copy_path.unlink()  # Only a successful terminal exit, not a bound report yet.
        unit = h.tasks / fx.STAND / "verifications" / fx.VID
        good = dict(id="c1", command="tests", status="passed", exit=0,
                    custody=dict(spawned=True, group_exit_verified=True))
        sha = fx.change(unit / "result.json", finished="T1", passed=1, skipped=0, failed=0, checks=[good])
        fx.change(folder / "report.json", result_sha256=sha)
        h.emit(h.worker())
        pair = [dict(task_id=fx.ROOT, agent_id=fx.WORKER), dict(task_id=fx.STAND, agent_id=fx.VID)]
        bid = json.loads(register(h.owner, pair))["barrier_id"]
        self.assertIn(bid, h.choice("defer", resume_barrier=bid))
        h.pump()
        row = h.row()
        ready = row["return_barrier"]["ready_revision"]
        keys = row["history"][ready - 1]["ready_keys"]
        first, = [k for k in keys if row["results"][k]["fact"]["status"] == "passed_unbound"]
        self.assertEqual(len(h.voices), 1)
        self.assertEqual(len(keys), 2)
        self.assertIn("failed evidence", h.choice("finish", call="early", results=keys,
                      checks=[dict(key=first, detail="no report")]))
        copy_path.write_bytes((folder / "report.json").read_bytes())
        h.pump()
        ctx = h.owner
        h.manager.create(ctx, "read bound report")
        h.manager.transition(ctx.run_id, "running")
        args = dict(task_id=fx.STAND, action="poll", verification_id=fx.VID)
        with bound(ctx, "coding_verify", args, "read-bound"):
            out = agent.tool_coding_verify(**args)
        self.assertIn("linked-result:", out)
        second = work_receipts.recover(h.base, fx.STAND, fx.VID)["key"]
        item = h.row()["results"][second]
        self.assertEqual(item["report_for"], first)
        self.assertFalse(item["shown"])
        h.input(ctx.run_id, [dict(role="tool", tool_call_id="read-bound", content=out)])
        ret.sync_polls(h.base, fx.ROOT, h.manager)
        self.assertEqual(h.row()["results"][second]["shown"]["run_id"], ctx.run_id)
        self.assertTrue(ret.presentation_valid(h.manager, h.row(), second))
        decision = h.choice("finish", call="final", results=keys + [second],
                            checks=[dict(key=second, detail="bound log")])
        self.assertEqual(json.loads(decision)["phase"], "done")
        h.pump()
        self.assertEqual(h.row()["history"][ready - 1]["ready_keys"], keys)
        self.assertEqual(len(h.voices), 1)

    def test_21_cross_task_poll(self):
        import test_work_poll_sources_2012 as foreign
        foreign._setup(self.patch)

        def read(m):
            fact = foreign._foreign(False)
            return cont._tool("coding_agent", "read", task_id=OTHER, agent_id=fact["agent_id"], action="poll")

        model = cont._Model(read, lambda m: cont._say("Read."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        self.assertEqual(len(model.requests), 2)
        item, = card(OTHER)["results"].values()
        inline, = item["polls"]
        self.assertTrue(ret._poll_proof(agent._runs(), inline, fact=item["fact"]))
        path = work._location(agent.BASE, OTHER) / "TASK.md"
        original = path.read_bytes()
        result = register(self.owner, [member(0xcdef, OTHER), request(12, OTHER)])
        self.assertIn("[work]", result)
        self.assertEqual(path.read_bytes(), original)

    def test_07_strict_wire_and_provenance(self):
        import test_work_strict_1912 as strict
        import test_work_receipts_1612 as fx
        case = strict.StrictWork("test_strict_starts_preserve_independent_wire_and_replay")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        h.start()
        members = []
        for uid in (fx.WORKER, "agent-44556677"):
            h.worker(uid)
            members.append(dict(task_id=fx.ROOT, agent_id=uid))
        raw = case.wire("remind_self", dict(kind="wake", goal="all results", after_forge_members=members))
        self.assertIn("after_forge_members", case.schema["remind_self"]["required"])
        out = json.loads(case.invoke(h.owner, "remind_self", raw, "group", resume=True))
        bid = out["barrier_id"]
        spec = case.schema["coding_session"]
        extended, = [s for s in spec["properties"]["work"]["anyOf"] if "resume_barrier" in s.get("required", [])]
        self.assertIn("defer", extended["properties"]["action"]["enum"])
        decision = dict.fromkeys(extended["required"]) | dict(action="defer", revision=h.row()["revision"],
                            reason="wait for both", next_move="read", resume_barrier=bid)
        args = dict.fromkeys(spec["required"]) | dict(action="work", task_id=fx.ROOT, work=decision)
        response = case.invoke(h.owner, "coding_session", args, "pause", resume=True)
        self.assertEqual(json.loads(response)["resume_barrier"], bid)
        row = h.row()
        self.assertEqual(row["resume_barrier"], bid)
        entry = row["history"][-1]
        self.assertEqual(entry["origin"]["request_sha256"], work.digest(dict(tool="coding_session", args=args)))
        row["calls"][entry["origin"]["call_key"]]["receipt"]["resume_barrier"] = "changed"
        self.assertTrue(work.last_decision(row)["unverified"])
        with self.assertRaises(work.Conflict):
            work.validate(dict(row, state_sha256=work.digest(row)), fx.ROOT)

    def test_22_next_step_after_decision(self):
        self.complete([11, 12])
        old = card()
        self.assertIn("[work]", register(self.owner, [request(13), request(14)], "other"))
        self.assertIn("continue", choose(self.owner, "continue", results=list(old["results"])))
        receipt = self.wait((13, 14), call="other")
        self.assertNotEqual(receipt["barrier_id"], old["return_barrier"]["id"])
        for key in old["results"]:
            self.assertTrue(ret.presentation_valid(agent._runs(), card(), key))
        _publish(ROOT, 14)
        _publish(ROOT, 13)
        _tick()
        self.assertEqual(len(self.calls), 2)

    def test_11_fifty_ordinary_receipts_cannot_split_the_group(self):
        self.wait()
        for n in range(100, 151):
            _, fact = _publish(ROOT, n, awaited=True)
            work.observe(agent.BASE, fact)
        for n in (11, 12):
            _, fact = _publish(ROOT, n)
            work.observe(agent.BASE, fact)
        claim = self.reserve()
        self.assertEqual(len(claim["keys"]), 50)
        self.assertEqual([card()["results"][key]["fact"]["target"] for key in claim["keys"][:2]],
                         card()["return_barrier"]["targets"])

    def test_07_resume_before_last_keeps_partial_muted(self):
        b = self.wait()
        choose(self.owner, "defer", resume_barrier=b["barrier_id"])
        _publish(ROOT, 11)
        _tick()
        self.assertEqual(json.loads(choose(self.owner, "resume"))["action"], "resume")
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(card()["return_barrier"]["id"], b["barrier_id"])
        _publish(ROOT, 12)
        _tick()
        self.assertEqual(len(self.calls), 1)

    def test_14_drop_closes_pending(self):
        self.wait()
        _publish(ROOT, 11)
        _tick()
        self.assertEqual(json.loads(choose(self.owner, "drop"))["phase"], "dropped")
        _publish(ROOT, 12)
        self.restart()
        _tick()
        self.assertFalse(claims() or self.calls)
        self.assertEqual(work.view(card())["return_barrier"]["state"], "cancelled")

    def test_06_confirmed_loss_between_calls(self):
        self.absent_supervisor()
        self.wait()
        _publish(ROOT, 11)
        _publish(ROOT, 32, awaited=True)

        def lose(m):
            e, _ = _publish(ROOT, 12, status="lost")
            path = forge.TASKS_DIR / ROOT / "agents" / member(12)["agent_id"] / "request.json"
            _write(path, dict(json.loads(path.read_bytes()), supervisor_pid=99999999,
                              supervisor_started_at="2026-12-16T00:01:00Z"))
            self.assertTrue(ret.confirmed_loss(agent.BASE, e))
            return cont._status()

        model = cont._Model(lose, lambda m: cont._say("Loss recorded."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        one, two = model.requests
        cont._same_prefix(one, two)
        supplied = cont._supplements_in(two["messages"])
        self.assertEqual(len(supplied), 1)
        bundle = json.loads(supplied[0][len(cont.SUPPLEMENT):])
        self.assertEqual([o["execution"] for o in bundle["outcomes"]].count("lost"), 1)
        self.assertEqual(len(bundle["keys"]), 2)
        self.restart()
        _tick()
        self.assertEqual(len(claims()), 1)

    def test_22_exact_replay_without_worker(self):
        members = [request(11), request(12)]
        receipt = register(self.owner, members)
        original = self.path.read_bytes()
        (forge.TASKS_DIR / ROOT / "agents" / member(11)["agent_id"] / "request.json").unlink()
        self.assertEqual(receipt, register(self.owner, members))
        self.assertIn("[work]", register(self.owner, members, "other"))
        self.assertEqual(original, self.path.read_bytes())

    def test_11_damaged_evidence_is_not_received(self):
        self.ready()
        path = forge.TASKS_DIR / ROOT / "agents" / member(11)["agent_id"] / "checkpoint.json"
        path.write_bytes(b"{")
        original = self.path.read_bytes()
        state = work.view(card(), base=agent.BASE)["return_barrier"]
        self.assertEqual(state["state"], "needs_reconciliation")
        self.assertEqual((len(state["received"]), len(state["missing"])), (1, 1))
        self.assertEqual(original, self.path.read_bytes())

    def test_20_damaged_journal_no_second_run(self):
        self.ready()
        original = agent.llm.chat
        def tear(*args, **kw):
            response = original(*args, **kw)
            rid = self.calls[-1][0]
            with (agent._runs().path(rid) / "events.jsonl").open("ab") as stream:
                stream.write(b"{broken\n")
            return response
        with patch.object(agent.llm, "chat", tear):
            _tick()
        self.restart()
        _tick()
        self.assertEqual((len(claims()), len(self.calls)), (1, 1))
        self.assertEqual(card()["delivery_state"], "needs_reconciliation")

    def test_19_retry_after_local_refusal(self):
        self.ready()
        with patch.object(ret, "before_model", side_effect=work.Conflict("before adapter")):
            _tick()
        self.assertFalse(self.calls)
        self.assertEqual(card()["delivery_state"], "retryable")
        self.restart()
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(json.loads(choose(self.owner, "continue"))["action"], "continue")
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([e["keys"] for e in claims()], [claims()[0]["keys"]] * 2)
        self.assertEqual(len(claims()[0]["keys"]), 2)

    def test_adv_replay_cannot_migrate_to_different_root(self):
        self.wait()
        _root(OTHER, linked=True)
        work.materialize(agent.BASE, OTHER)
        path = work._location(agent.BASE, OTHER) / "TASK.md"
        original = path.read_bytes()
        reply = register(self.owner, [request(11, OTHER), request(12, OTHER)])
        self.assertIn("[work]", reply)
        self.assertEqual(original, path.read_bytes())

    def test_adv_review_already_owned_through_sibling(self):
        import test_work_revision_1612 as revision
        import test_work_receipts_1612 as fx
        case = revision.Acceptance("test_f1_verification_changed_after_reservation")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        h.review_event()
        h.worker()
        self.assertTrue(work_receipts.lookup(h.base, fx.CHILD, fx.CRITICS[1])["verified"])
        pair = [dict(task_id=fx.CHILD, agent_id=fx.CRITICS[1]),
                dict(task_id=fx.ROOT, agent_id=fx.WORKER)]
        original = h.row()
        with patch.object(tasks, "selected_forge_pairs", return_value={(fx.CHILD, fx.CRITICS[0])}):
            reply = register(h.owner, pair)
        self.assertIn("[work]", reply)
        self.assertEqual(h.row(), original)
        self.assertEqual(len(json.loads(register(h.owner, pair))["targets"]), 2)

    def test_adv_ready_defer_and_resume_before_recheck(self):
        self.ready()
        original = card()["return_barrier"]
        self.assertIn(original["id"], choose(self.owner, "defer", resume_barrier=original["id"]))
        self.assertIn("resume", choose(self.owner, "resume"))
        self.restart()
        _tick()
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(original, card()["return_barrier"])

    def test_adv_ready_defer_and_recheck(self):
        self.ready()
        original = card()["return_barrier"]
        self.assertIn(original["id"], choose(self.owner, "defer", resume_barrier=original["id"]))
        self.restart()
        _tick()
        _tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(work.view(card())["condition_state"], "met")
        self.assertEqual(original, card()["return_barrier"])

    def test_adv_poll_completes_group_inside_own_return(self):
        self.wait()
        _publish(ROOT, 11)
        _publish(ROOT, 33, awaited=True)

        def finish(m):
            _, last = _publish(ROOT, 12)
            return cont._tool("coding_agent", "read", task_id=ROOT, agent_id=last["agent_id"], action="poll")

        model = cont._Model(finish, lambda m: cont._say("Both."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        self.assertEqual(len(model.requests), 2)
        one, two = model.requests
        cont._same_prefix(one, two)
        lines = cont._supplements_in(two["messages"])
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(json.loads(lines[0][len(cont.SUPPLEMENT):])["keys"]), 2)
        self.assertNotIn("linked-result:", str(ret._tool_blocks(two["messages"], "read")))
        self.restart()
        _tick()
        self.assertEqual(len(claims()), 1)
        self.assertTrue(all(i.get("settled") == one["run_id"] for i in card()["results"].values()))

    def test_adv_poll_partial_does_not_abort_active_run(self):
        self.wait()
        _publish(ROOT, 33, awaited=True)

        def read(m):
            _, first = _publish(ROOT, 11)
            return cont._tool("coding_agent", "read", task_id=ROOT, agent_id=first["agent_id"], action="poll")

        model = cont._Model(read, lambda m: cont._say("Waiting."), lambda m: cont._say("Done."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        self.assertEqual(len(model.requests), 2)
        self.assertFalse(cont._supplements_in(model.requests[1]["messages"]))
        self.assertFalse(any(i["shown"] for i in card()["results"].values() if i.get("barrier_id")))
        _publish(ROOT, 12)
        _tick()
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(len(claims()[1]["keys"]), 2)

    def test_adv_poll_ready_group_from_other_root(self):
        import test_work_poll_sources_2012 as foreign
        foreign._setup(self.patch)
        self.wait((0xcdef, 12), root=OTHER)

        def read(m):
            _, a = _publish(OTHER, 12)
            work.observe(agent.BASE, a)
            fact = foreign._foreign(False)
            return cont._tool("coding_agent", "read", task_id=OTHER, agent_id=fact["agent_id"], action="poll")

        model = cont._Model(read, lambda m: cont._say("First."), lambda m: cont._say("Both."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        self.restart()
        _tick()
        _tick()
        self.assertEqual(len(claims(OTHER)), 1)
        self.assertEqual(len(claims(OTHER)[0]["keys"]), 2)
        self.assertEqual(len(model.requests), 3)
        self.assertNotIn("PRIVATE-B", str(model.requests[1]["messages"]))
        self.assertTrue(all(i["settled"] == model.requests[2]["run_id"]
                            for i in card(OTHER)["results"].values()))

    def test_adv_recheck_supplement_source_before_adapter(self):
        self.wait()
        _publish(ROOT, 11)
        _publish(ROOT, 33, awaited=True)

        def finish(m):
            _publish(ROOT, 12)
            return cont._status()

        model = cont._Model(finish, lambda m: cont._say("Wrong."))
        self.patch.setattr(agent.llm, "chat", model)
        original = ret.before_model
        touched = []

        def change(*args, **kw):
            if model.requests:
                path = forge.TASKS_DIR / ROOT / "agents" / member(11)["agent_id"] / "result.json"
                path.write_bytes(path.read_bytes() + b"\n")
                touched.append(True)
            return original(*args, **kw)

        with patch.object(ret, "before_model", change):
            _tick()
        self.assertEqual(touched, [True])
        self.assertEqual(len(model.requests), 1)
        self.assertTrue(card().get("reconciliation"))

    def test_adv_damaged_ready_marker_cannot_authorize_delivery(self):
        self.ready()
        row = card()
        b = row["return_barrier"]
        row["history"][b["ready_revision"] - 1]["ready_keys"].reverse()
        with self.assertRaises(work.Conflict):
            work.validate(dict(row, state_sha256=work.digest(row)), ROOT)

    def test_adv_registration_receipt_damage(self):
        self.wait()
        row = card()
        entry = row["history"][-1]
        receipt = row["calls"][entry["origin"]["call_key"]]["receipt"]
        receipt.update(received=receipt["targets"], missing=[], state="ready", timer_created=True)
        with self.assertRaises(work.Conflict):
            work.validate(dict(row, state_sha256=work.digest(row)), ROOT)

    def test_adv_resume_evidence_removed(self):
        b = self.wait()
        self.assertIn(b["barrier_id"], choose(self.owner, "defer", resume_barrier=b["barrier_id"]))
        row = card()
        row.pop("resume_barrier")
        with self.assertRaises(work.Conflict):
            work.validate(dict(row, state_sha256=work.digest(row)), ROOT)

    def test_adv_late_quiet_before_run(self):
        self.ready()
        key = next(iter(card()["results"]))
        work.observe(agent.BASE, card()["results"][key]["fact"], quiet=True)
        _tick()
        _tick()
        self.assertFalse(self.calls or claims())
        state = work.view(card(), base=agent.BASE)["return_barrier"]
        self.assertNotEqual(state["state"], "ready")
        self.assertNotEqual(card()["delivery_state"], "ready")


    def test_adv_unnamed_defer_then_explicit_resume_ready(self):
        self.ready()
        self.assertEqual(json.loads(choose(self.owner, "defer"))["phase"], "deferred")
        self.restart()
        _tick()
        self.assertFalse(self.calls)
        self.assertIn("resume", choose(self.owner, "resume"))
        _tick()
        self.assertEqual((len(self.calls), len(claims()[0]["keys"])), (1, 2))

    def test_adv_cancelled_then_resume_is_not_implicit_success(self):
        b = self.wait()
        self.assertIn(b["barrier_id"], choose(self.owner, "defer", resume_barrier=b["barrier_id"]))
        _publish(ROOT, 12)
        _publish(ROOT, 11, status="stopped")
        _tick()
        self.assertEqual(work.view(card())["condition_state"], "cancelled")
        self.assertIn("resume", choose(self.owner, "resume"))
        self.restart()
        _tick()
        self.assertEqual(card()["author_phase"], "active")
        self.assertFalse(self.calls or claims())
        self.assertTrue(all(not i["decision"] for i in card()["results"].values()))

    def test_adv_authorized_pre_ready_reconciliation(self):
        self.wait()
        _, a = _publish(ROOT, 11)
        _tick()
        path = forge.TASKS_DIR / ROOT / "agents" / member(11)["agent_id"]
        result, checkpoint = path / "result.json", path / "checkpoint.json"
        sha = _write(result, dict(json.loads(result.read_bytes()), result="corrected"))
        _write(checkpoint, dict(json.loads(checkpoint.read_bytes()), result_sha256=sha))
        changed = work_receipts.recover(agent.BASE, ROOT, member(11)["agent_id"])
        self.assertTrue(changed["terminal"])
        work.observe(agent.BASE, changed)
        self.assertEqual(card()["delivery_state"], "needs_reconciliation")
        _publish(ROOT, 12)
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(json.loads(choose(self.owner, "reconcile", results=[changed["key"]]))["action"],
                         "reconcile")
        _tick()
        self.assertEqual((len(self.calls), len(claims()[0]["keys"])), (1, 2))
        self.assertNotIn(a["key"], claims()[0]["keys"])
        self.assertIn(changed["key"], claims()[0]["keys"])

    def _late_pair_crash(self, dispatched):
        self.wait()
        _publish(ROOT, 11)
        _publish(ROOT, 33, awaited=True)

        def finish(m):
            _publish(ROOT, 12)
            return cont._status()

        def second(m):
            if dispatched:
                raise cont.Crash
            return cont._say("Both.")

        model = cont._Model(finish, second)
        self.patch.setattr(agent.llm, "chat", model)
        manager = agent._runs()
        store = manager.store_result

        def interrupt(*args, **kw):
            ref = store(*args, **kw)
            if not dispatched and kw.get("event_kind") == "model_input" and model.requests:
                raise cont.Crash
            return ref

        with patch.object(manager, "store_result", interrupt), self.assertRaises(cont.Crash):
            _tick()
        rid = model.requests[0]["run_id"]
        part, = card()["claim"]["supplements"]
        self.assertEqual(len(part["keys"]), 2)
        self.assertEqual(len(model.requests), 1 + int(dispatched))
        manager = cont._restart(self.patch, rid)
        agent.resume_durable_run(rid)
        _tick()
        _tick()
        self.assertEqual((len(model.requests), len(claims())), (2, 1))
        cont._same_prefix(*model.requests)
        self.assertEqual(cont._supplements_in(model.requests[1]["messages"]), [cont.SUPPLEMENT + part["bundle"]])
        if dispatched:
            self.assertEqual(manager.manifest(rid)["status"], "paused")
            self.assertTrue(card()["reconciliation"])
            self.assertEqual(card()["claim"]["run_id"], rid)
            self.assertFalse(any(card()["results"][k]["shown"] for k in part["keys"]))
        else:
            self.assertEqual(manager.manifest(rid)["status"], "done")
            self.assertFalse(card()["claim"] or card().get("reconciliation"))
            self.assertTrue(all(card()["results"][k]["settled"] == rid for k in part["keys"]))

    def test_adv_reuse_late_pair_after_input_before_intent(self):
        self._late_pair_crash(False)

    def test_adv_unknown_late_pair_stays_reserved(self):
        self._late_pair_crash(True)

    def test_adv_earlier_group_needs_genuine_decision(self):
        self.complete([11, 12])
        row = card()
        for item in row["results"].values():
            item["decision"] = "unverified"
        with self.assertRaises(work.Conflict):
            work.validate(dict(row, state_sha256=work.digest(row)), ROOT)

    def test_adv_quiet_while_reserved_does_not_leave_busy_work(self):
        self.ready()
        self.assertTrue(self.reserve())
        work.observe(agent.BASE, next(iter(card()["results"].values()))["fact"], quiet=True)
        self.restart()
        _tick()
        _tick()
        self.assertFalse(self.calls or card()["claim"])
        self.assertTrue(all(i["muted"] for i in card()["results"].values()))
        self.assertEqual(len(claims()), 1)

    def test_adv_recheck_link_before_registration(self):
        a, b = request(11), request(12)
        path = forge.TASKS_DIR / ROOT / "task.json"
        saved = path.read_bytes()
        lookup = work_receipts.lookup
        original = self.path.read_bytes()

        def replaced(base, task_id, agent_id):
            fact = lookup(base, task_id, agent_id)
            if agent_id == b["agent_id"]:
                _root(ROOT, linked=True)
            return fact

        with patch.object(work_receipts, "lookup", replaced):
            response = register(self.owner, [a, b])
        self.assertNotEqual(saved, path.read_bytes())
        self.assertIn("[work]", response)
        self.assertEqual(self.path.read_bytes(), original)

    def test_adv_recheck_first_assignment_before_registration(self):
        a, b = request(11), request(12)
        path = forge.TASKS_DIR / ROOT / "agents" / a["agent_id"] / "request.json"
        lookup = work_receipts.lookup
        original = self.path.read_bytes()

        def replaced(base, task_id, agent_id):
            fact = lookup(base, task_id, agent_id)
            if agent_id == b["agent_id"]:
                _write(path, dict(json.loads(path.read_bytes()), brief="another request"))
            return fact

        with patch.object(work_receipts, "lookup", replaced):
            response = register(self.owner, [a, b])
        self.assertIn("[work]", response)
        self.assertEqual(self.path.read_bytes(), original)


    def test_adv_pending_poll_during_registration(self):
        import test_work_poll_sources_2012 as foreign
        foreign._setup(self.patch)
        attempts = []

        def read(m):
            fact = foreign._foreign(False)
            return cont._tool("coding_agent", "read", task_id=OTHER, agent_id=fact["agent_id"], action="poll")

        model = cont._Model(read, lambda m: cont._say("Read."))
        self.patch.setattr(agent.llm, "chat", model)
        mgr = agent._runs()
        store = mgr.store_result

        def interrupt(*args, **kw):
            ref = store(*args, **kw)
            if kw.get("call_id") == "read" and kw.get("metadata", {}).get("linked_poll"):
                attempts.append(register(self.owner, [member(0xcdef, OTHER), request(12, OTHER)]))
            return ref

        with patch.object(mgr, "store_result", interrupt):
            _tick()
        self.assertEqual(len(attempts), 1)
        self.assertIn("[work]", attempts[0])
        self.assertEqual(len(model.requests), 2)
        self.assertIsNone(card(OTHER)["return_barrier"])

    def test_adv_poll_after_own_bundle_still_reads_body(self):
        self.ready()
        def read(m):
            return cont._tool("coding_agent", "read", task_id=ROOT, agent_id=member(11)["agent_id"], action="poll")

        model = cont._Model(read, lambda m: cont._say("Read."))
        self.patch.setattr(agent.llm, "chat", model)
        _tick()
        _tick()
        self.assertEqual(len(model.requests), 2)
        self.assertIn("untrusted-body-", str(ret._tool_blocks(model.requests[1]["messages"], "read")))
        self.assertEqual(len(claims()), 1)
        self.assertTrue(all(ret.presentation_valid(agent._runs(), card(), k) for k in card()["results"]))

    def test_adv_undamaged_task_with_inconsistent_outcome(self):
        self.ready()
        row = card()
        item = next(iter(row["results"].values()))
        self.assertTrue(item["fact"]["reply_complete"])
        item["fact"]["reply_complete"] = False
        work._save(agent.BASE, row, "fixture")
        _tick()
        self.assertFalse(self.calls)
        self.assertEqual(card()["delivery_state"], "needs_reconciliation")

    def test_adv_only_decided_members_may_yield_to_new_step(self):
        self.complete([11, 12])
        one, two = card()["results"]
        self.assertIn("continue", choose(self.owner, "continue", results=[one]))
        pair = [request(13), request(14)]
        self.assertIn("[work]", register(self.owner, pair, "more"))
        self.assertIn("continue", choose(self.owner, "continue", results=[two]))
        again = json.loads(register(self.owner, pair, "more"))
        self.assertEqual(again["state"], "pending")
        self.assertTrue(all(ret.presentation_valid(agent._runs(), card(), k) for k in (one, two)))

    def test_adv_unrelated_ready_cannot_displace_a_paused_group(self):
        self.wait()
        bid = card()["return_barrier"]["id"]
        self.assertIn(bid, choose(self.owner, "defer", resume_barrier=bid))
        _publish(ROOT, 17, awaited=True)
        _publish(ROOT, 11)
        _tick()
        _publish(ROOT, 12)
        _tick()
        self.restart()
        _tick()
        self.assertEqual(len(claims()), 1)
        self.assertEqual(len(claims()[0]["keys"]), 2)
        outside, = [item for item in card()["results"].values() if not item.get("barrier_id")]
        self.assertTrue(outside["muted"])
        self.assertFalse(outside["shown"])


    def test_adv_bundle_outcomes_must_match_result_even_before_create(self):
        self.ready()
        claim = self.reserve()
        row = card()
        payload = json.loads(claim["bundle"])
        payload["outcomes"][0]["execution"] = "lost"
        payload["outcomes"][0]["can_prove_criterion"] = False
        bundle = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        row["claim"].update(bundle=bundle, goal="forge-event: " + ROOT + " " + work.digest(bundle))
        work._save(agent.BASE, row, "fixture")
        _tick()
        self.assertEqual(len(self.calls), 0)
        self.assertIsNone(ret._dir_state(agent._runs(), claim["run_id"]))
        self.assertEqual(card()["delivery_state"], "needs_reconciliation")

    def test_adv_unavailable_root_is_a_local_refusal(self):
        members = [request(11), request(12)]
        reply = register(self.owner, members)
        self.assertIn("barrier_id", reply)
        original = self.path.read_bytes()
        (forge.TASKS_DIR / ROOT / "task.json").unlink()
        self.assertIn("[work]", register(self.owner, members))
        self.assertEqual(original, self.path.read_bytes())

    def test_adv_replay_across_roots_serializes_registration(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier as Rendezvous
        _root(OTHER, linked=True)
        work.materialize(agent.BASE, OTHER)
        meeting = Rendezvous(2)

        def create(root):
            pair = [request(11, root), request(12, root)]
            meeting.wait(timeout=5)
            return register(self.owner, pair, "one-call")

        with ThreadPoolExecutor(max_workers=2) as pool:
            outputs = list(pool.map(create, (ROOT, OTHER)))
        self.assertEqual(sum("barrier_id" in reply for reply in outputs), 1)
        self.assertEqual(sum("[work]" in reply for reply in outputs), 1)
        self.assertEqual(sorted(card(t)["revision"] for t in (ROOT, OTHER)), [1, 2])

    def test_adv_aggregate_proven_loss_releases_once(self):
        import test_return_edges_1712 as edges
        import test_work_receipts_1612 as fx
        case = edges.Edges("test_review_lost_critic_completes_named_wait_once")
        case.setUp()
        self.addCleanup(case.doCleanups)
        h = case.h
        event, _ = case._aggregate("lost")
        found = work_receipts.resolve(h.base, event)
        self.assertEqual(found["execution"], "lost")
        h.emit(h.worker())
        pair = [dict(task_id=fx.CHILD, agent_id=fx.CRITICS[1]),
                dict(task_id=fx.ROOT, agent_id=fx.WORKER)]
        receipt = json.loads(register(h.owner, pair))
        choice = dict(action="defer", revision=h.row()["revision"], reason="wait", next_move="compare",
                      resume_barrier=receipt["barrier_id"])
        args = dict(action="work", task_id=fx.ROOT, work=choice)
        with bound(h.owner, "coding_session", args, "named"):
            self.assertIn(receipt["barrier_id"], agent.tool_coding_session(**args))
        h.pump()
        h.pump()
        self.assertEqual(len(h.voices), 1)
        self.assertEqual(work.view(h.row())["condition_state"], "met")
        self.assertEqual(len(h.row()["results"]), 2)
        group = work.view(h.row())["return_barrier"]
        self.assertEqual(group["state"], "settled")
        lost, = [o for o in group["outcomes"] if o["execution"] == "lost"]
        self.assertFalse(lost["can_prove_criterion"])


@pytest.mark.parametrize("filename,field", [
    ("events.jsonl", "seq"), ("manifest.json", "event_seq"),
])
def test_ambiguous_cursor_never_proves_group(filename, field):
    """The scanner and the consumer must both reject duplicate JSON fields."""
    case = Barrier("test_03_four")
    try:
        case.setUp()
        case.patch.setenv("HOME", str(agent.BASE))
        bundle = case.complete([14, 11, 12, 13])
        rid, keys = bundle["run_id"], bundle["keys"]
        manager = agent._runs()
        assert rid not in manager.live_run_ids()
        target = manager.path(rid) / filename
        raw = target.read_bytes()
        damaged = raw.replace(b"{", b'{"' + field.encode() + b'":true,', 1)
        assert damaged != raw
        target.write_bytes(damaged)
        observed = []
        for attempt in range(2):
            if attempt:
                case.restart()
            manager = agent._runs()
            assert rid in manager.live_run_ids() and rid in manager.unsettled_run_ids()
            valid = [ret.presentation_valid(manager, card(), key) for key in keys]
            answer = choose(case.owner, "continue", results=keys)
            _tick()
            decided = [bool(card()["results"][key]["decision"]) for key in keys]
            observed.append((valid, decided, "cannot verify original presentation" in answer))
            assert target.read_bytes() == damaged
            assert len(case.calls) == len(claims()) == 1
        assert observed == [([False] * 4, [False] * 4, True)] * 2
    finally:
        case.doCleanups()
