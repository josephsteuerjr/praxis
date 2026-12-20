"""A linked private turn may explicitly read another card without adopting its wakes."""
import json

import pytest

import agent
import forge
import run_context
import run_manager
import run_resume
import work_bridge
import work_lifecycle as work
import work_receipts
import work_return as wr
from core import events, subagents
from test_work_continuation_1912 import (Crash, _Model, _arrives, _await_in_run, _card, _inputs,
                                         _restart, _say, _supplements_in, _tool)
from test_work_pump_1612 import OTHER, ROOT, _pending, _publish, _root, _tick, _write, pump


def _setup(monkeypatch):
    for name in ("PRAXIS_WORK_LOOP", "PRAXIS_CHAT_REPLY_HAND", "PRAXIS_TOOLS_POINTERS"):
        monkeypatch.setenv(name, "off")
    _root(OTHER, linked=True)
    work.materialize(agent.BASE, OTHER)
    _publish(ROOT, 61500, awaited=True)


def _foreign(preview):
    uid = "agent-0000cdef"
    unit = forge.TASKS_DIR / OTHER / "agents" / uid
    request = dict(task_id=OTHER, id=uid, role="worker", created="2026-12-16T00:01:00Z", root="/offline")
    assignment = _write(unit / "request.json", request)
    result = dict(status="done", finished="2026-12-16T00:02:00Z", role="worker",
                  generation="c" * 32, result="B" * (21000 if preview else 20))
    sha = _write(unit / "result.json", result)
    _write(unit / "checkpoint.json", dict(next_boundary="settled", task_id=OTHER, unit_id=uid,
           generation=result["generation"], request_sha256=assignment, result_sha256=sha))
    (unit / "supervisor.log").write_text("PRIVATE-B\n" * 700)
    event = events.emit("subagent_result", "forge", subagents.normalize(
        OTHER, uid, result, request, result_sha256=sha), dedup_key=subagents.event_key(OTHER, uid))
    fact = work_receipts.resolve(agent.BASE, event)
    assert fact["verified"] and fact["terminal"]
    return fact


def _other():
    return work.read(agent.BASE, OTHER)


def _reconcile():
    ctx = run_context.RunContext.create(kind="task_window", goal="review",
                                        principal_id="praxis:self", scope="owner")
    op = dict(action="reconcile", revision=_other()["revision"], reason="review")
    args = dict(action="work", task_id=OTHER, work=op)
    req = dict(tool="coding_session", args=args)
    call = dict(req, model_request=req, run_id=ctx.run_id, call_id="reconcile")
    assert json.loads(work_bridge.decide(agent.BASE, OTHER, call, ctx, op, agent._runs()))["action"] == "reconcile"


@pytest.mark.parametrize("preview", [False, True])
@pytest.mark.parametrize("mode", ["clean", "quiet", "source", "lost", "active", "wrong-binding"])
def test_other_card_and_own_supplement(pump, monkeypatch, preview, mode):
    _setup(monkeypatch)
    seen = []

    def first(m):
        _arrives(m, 61501)
        b = _foreign(preview)
        seen.append(b)
        if mode == "lost":
            _await_in_run(b)
        return _tool("coding_agent", "read", task_id=OTHER, agent_id=b["agent_id"], action="poll")

    def second(m):
        if mode == "lost":
            raise TimeoutError("answer unavailable")
        if mode == "active":
            wr.sync_polls(agent.BASE, OTHER, agent._runs())
        return _say("Checked.")

    model = _Model(first, second, lambda m: _say("Unexpected replay."))
    monkeypatch.setattr(agent.llm, "chat", model)
    mgr = agent._runs()
    original = mgr.store_result

    def save(rid, value, **kw):
        if mode == "wrong-binding" and kw.get("call_id") == "read" and kw.get("metadata"):
            kw["metadata"].pop("linked_poll", None)
        ref = original(rid, value, **kw)
        if kw.get("event_kind") == "model_input" and len(model.requests) == 1:
            b, = seen
            if mode == "quiet":
                work.observe(agent.BASE, b, quiet=True)
            if mode == "source":
                path = forge.TASKS_DIR / OTHER / "agents" / b["agent_id"] / "result.json"
                path.write_text(json.dumps(dict(json.loads(path.read_bytes()), result="new")))
        return ref

    monkeypatch.setattr(mgr, "store_result", save)
    _tick()
    b, = seen
    key = b["key"]
    rid = model.requests[0]["run_id"]
    event, data = _inputs(rid)[1]
    text, = wr._tool_blocks(data["messages"], "read")
    assert "PRIVATE-B" in text and ('"view_truncated": true' in text) is preview
    assert ("linked-result:" in text) is not preview
    extra = str(_supplements_in(data["messages"]))
    assert key not in extra and model.late[0][1]["key"] in extra
    if mode in ("quiet", "source", "wrong-binding"):
        assert len(model.requests) == 1
        assert any(e.get("linked_not_dispatched") and e.get("call_id") == event["call_id"]
                   for e in mgr.iter_events(rid, strict=True))
        return
    assert len(model.requests) == 2 and wr._tool_blocks(model.requests[1]["messages"], "read") == [text]
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    _tick()
    _tick()
    if mode == "lost":
        for _ in range(2):
            assert _other()["reconciliation"]["keys"] == [key] and not _other()["claim"]
            _reconcile()
            _tick()
        assert _other()["reconciliation"] and not _other()["results"][key]["shown"]
        assert _card()["claim"] and _pending()
    else:
        assert not _other().get("reconciliation") and not _pending()
        assert wr.presentation_valid(agent._runs(), _other(), key) is not preview
        assert wr.presentation_valid(agent._runs(), _card(), model.late[0][1]["key"])
    assert len(model.requests) == 2


@pytest.mark.parametrize("alter", ["extra-lines", "replace", "no-ref", "wrong-body",
                                    "foreign-run", "foreign-id", "wrong-digest"])
def test_short_projection_cannot_borrow_supplement(pump, monkeypatch, alter):
    _setup(monkeypatch)

    def first(m):
        b = _arrives(m, 61510)
        return _tool("coding_agent", "read", action="poll", task_id=ROOT, agent_id=b["agent_id"])

    render = agent._result_for_model

    def damage(ref):
        text = render(ref)
        if ref.get("call_id") == "read":
            assert not ref["inline"]["truncated"]
            body, tail = text.rsplit("\n[ResultRef run=", 1)
            if alter == "extra-lines":
                return text + "\n[unrelated material]"
            if alter == "replace":
                return "unrelated"
            if alter == "no-ref":
                return body
            if alter == "wrong-body":
                return "other content\n" + text
            before, after = {"foreign-run": (ref["run_id"], "run-unrelated"),
                             "foreign-id": (ref["result_id"], "result-wrong"),
                             "wrong-digest": (ref["sha256"], "0" * 64)}[alter]
            assert before in tail
            return body + "\n[ResultRef run=" + tail.replace(before, after)
        return text

    model = _Model(first, lambda m: _say("Should not be called."))
    monkeypatch.setattr(agent, "_result_for_model", damage)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    rid = model.requests[0]["run_id"]
    event, data = _inputs(rid)[1]
    assert model.late[0][1]["key"] in str(_supplements_in(data["messages"]))
    assert len(model.requests) == 1 and any(
        e.get("linked_not_dispatched") and e.get("call_id") == event["call_id"]
        for e in agent._runs().iter_events(rid, strict=True))


@pytest.mark.parametrize("effect", ["none", "write", "pending", "cut"])
def test_control_refusal_in_complete_checkpoint(pump, monkeypatch, effect):
    _setup(monkeypatch)
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "on")
    monkeypatch.setenv("PRAXIS_WORK_DOD", "on")
    model = _Model(lambda m: _tool("task_control", "refused", action="done"),
                   lambda m: _tool("task_control", "fixed", action="done", evidence="reviewed"))
    monkeypatch.setattr(agent.llm, "chat", model)
    marker = agent.BASE / "synthetic-effect"
    if effect == "cut":
        for i in range(48):
            marker.with_suffix("." + str(i)).write_text("read")
    mgr = agent._runs()
    invoke, store = agent._with_live_hands, mgr.store_result

    def before(name, impl, args):
        if name == "task_control":
            if effect == "write":
                marker.write_text("changed")
            if effect == "pending":
                agent._TOOL_EXECUTION.get()["_pending_hand"] = ("child", "test", "offline")
            if effect == "cut":
                for i in range(48):
                    marker.with_suffix("." + str(i)).read_bytes()
        return invoke(name, impl, args)

    def die(rid, value, **kw):
        ref = store(rid, value, **kw)
        if model.requests and kw.get("event_kind") == "run_checkpoint":
            raise Crash
        return ref

    with monkeypatch.context() as crash:
        crash.setattr(agent, "_with_live_hands", before)
        crash.setattr(mgr, "store_result", die)
        with pytest.raises(Crash):
            _tick()
    rid = model.requests[0]["run_id"]
    mgr = _restart(monkeypatch, rid)
    assert run_resume.plan_resume(mgr, rid).kind == "continue_checkpoint"
    agent.resume_durable_run(rid)
    _tick()
    receipt, = [e for e in mgr.iter_events(rid, strict=True)
                if e["kind"] == "tool_result" and e.get("call_id") == "refused"]
    meta = receipt["metadata"]
    assert meta["outcome"] == "refused"
    assert run_resume._inert_closing_refusal(meta) is (effect == "none")
    if effect == "none":
        assert len(model.requests) == 2 and mgr.manifest(rid)["status"] == "done"
        assert not _card()["claim"] and not _pending()
    else:
        assert len(model.requests) == 1 and mgr.manifest(rid)["status"] != "done"
        assert _card()["claim"] and _pending()


@pytest.mark.parametrize("fault", ["none", "missing", "other", "args", "in_doubt", "failed", "order", "duplicate"])
def test_confirmed_poll_requires_consistent_start(pump, monkeypatch, fault):
    _setup(monkeypatch)

    def first(m):
        b = _arrives(m, 61511)
        return _tool("coding_agent", "read", action="poll", task_id=ROOT, agent_id=b["agent_id"])

    model = _Model(first, lambda m: _say("Done."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with monkeypatch.context() as hold:
        hold.setattr(events, "mark_forge_publications", lambda *a, **kw: False)
        _tick()
        _tick()
    event, b = model.late[0]
    rid = model.requests[0]["run_id"]
    manager = agent._runs()
    assert wr.presentation_valid(manager, _card(), b["key"])
    assert not _supplements_in(model.requests[1]["messages"])
    rows = list(manager.iter_events(rid, strict=True))
    start, result = [e for e in rows if e.get("call_id") == "read" and
                     e["kind"] in ("tool_started", "tool_result")]
    if fault == "missing":
        start["kind"] = "tool_diagnostic"
    if fault == "other":
        start["tool"] = "coding_session"
    if fault == "args":
        start["args"]["agent_id"] = "agent-aaaaaaaa"
    if fault in ("in_doubt", "failed"):
        result["metadata"]["outcome"] = fault
    if fault == "order":
        a, bpos = start["seq"], result["seq"]
        rows[a - 1], rows[bpos - 1] = dict(result, seq=a), dict(start, seq=bpos)
    if fault == "duplicate":
        i = next(i for i, e in enumerate(rows) if e["kind"] == "model_preparation_timing")
        rows[i] = dict(start, seq=i + 1)
    if fault != "none":
        (manager._find(rid) / "events.jsonl").write_bytes(
            b"".join((json.dumps(e, ensure_ascii=False) + "\n").encode() for e in rows))
    _tick()
    _tick()
    assert wr.presentation_valid(manager, _card(), b["key"]) is (fault == "none")
    assert (event["dedup_key"] not in _pending()) is (fault == "none")
    assert len(model.requests) == 2
