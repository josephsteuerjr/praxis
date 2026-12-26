"""Run only in the complete R16 test environment. No network or real messages."""
import json

import pytest

import agent
import forge
import run_context
import run_manager
import run_resume
import work_closing
import work_lifecycle as work
import work_loop
import work_return
from test_work_pump_1612 import pump, _publish, _tick, _pending, _write, _decision, ROOT, OTHER


class Crash(BaseException):
    pass


def _setup(monkeypatch, action, *, shape="native", interrupt="", mutate=None):
    monkeypatch.setenv("PRAXIS_CHAT_REPLY_HAND", "on" if shape != "text" else "off")
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "off")
    monkeypatch.setenv("PRAXIS_TOOLS_POINTERS", "off")
    event, fact = _publish(ROOT, 8101, awaited=True)
    manager = agent._runs()
    calls, effects, ends = [], [], []
    def effect(**kw):
        effects.append(kw)
        return "unexpected effect"
    for name in ("send_message", "coding_agent"):
        monkeypatch.setitem(agent.TOOL_IMPL, name, effect)
    def model(*a, **kw):
        ctx = run_context.current_run(required=True)
        calls.append(ctx.run_id)
        row = work.read(agent.BASE, ROOT)
        if len(calls) == 1:
            key = fact["key"]
            choice = dict(action=action, revision=row["revision"] + int(not row["results"][key]["shown"]),
                          results=[key], reason="checked", next_move="verify")
            if action == "finish":
                choice["checks"] = [dict(key=key, detail="ok")]
            blocks = [dict(type="tool_use", id="decide", name="coding_session",
                           input=dict(action="work", task_id=ROOT, work=choice))]
        else:
            if len(calls) > (3 if shape == "repair" else 2):
                raise AssertionError("extra model request after closing")
            if mutate is not None:
                mutate(ctx, row, manager)
            if shape == "text":
                return agent.llm.LLMResponse(stop_reason="end_turn",
                                             blocks=[dict(type="text", text="ok")])
            outcome = "blocked" if action == "block" else "wait" if action == "defer" else "done"
            end = dict(type="tool_use", id="end-" + str(len(calls)), name="end_turn",
                       input=dict(outcome=outcome, note="check evidence"))
            send = dict(type="tool_use", id="send", name="send_message", input=dict(to="42", text="x"))
            blocks = [end]
            if shape == "repair" and len(calls) == 2:
                end["input"] = {"outcome": "blocked", "note": " "}
            if shape == "wrapper":
                blocks = [dict(end, name="call", input=dict(name="end_turn", args_json='{"outcome":"done"}'))]
            if shape == "mixed":
                blocks.append(send)
            if shape == "mixed_reverse":
                blocks.insert(0, send)
            if shape == "send":
                blocks = [send]
            if shape == "worker":
                blocks = [dict(end, name="coding_agent", input=dict(task_id=ROOT, action="start"))]
            if shape == "write":
                blocks = [dict(end, name="coding_session", input=dict(
                    action="work", task_id=ROOT, work=dict(action="resume", reason="no",
                                                          next_move="no", revision=row["revision"])))]
        return agent.llm.LLMResponse(stop_reason="tool_use", blocks=blocks)
    monkeypatch.setattr(agent.llm, "chat", model)
    save, start = manager.store_result, manager.start_tool
    def store(rid, value, **kw):
        ref = save(rid, value, **kw)
        kind, cid = kw.get("event_kind", "tool_result"), kw.get("call_id")
        if kind == "tool_result" and str(cid).startswith("end-"):
            ends.append(kw.get("metadata", {}).get("outcome"))
        if ((interrupt == "pending_decision" and kind == "model_output" and len(calls) == 1)
                or (interrupt == "decision_result" and kind == "tool_result" and cid == "decide")
                or (interrupt == "decision_checkpoint" and kind == "run_checkpoint"
                    and json.loads(value)["iteration"] == 1)
                or (interrupt == "pending" and kind == "model_output" and len(calls) == 2)
                or (interrupt == "accepted" and kind == "tool_result" and cid == "end-2")
                or (interrupt == "checkpoint" and kind == "run_checkpoint"
                    and json.loads(value)["iteration"] == 2)):
            raise Crash
        return ref
    def begin(*a, **kw):
        value = start(*a, **kw)
        if a[1] == "end-2":
            if interrupt == "outstanding":
                raise Crash
            if interrupt == "late_stop":
                _write(forge.TASKS_DIR / ROOT / "control.json", {"action": "stop"})
        return value
    monkeypatch.setattr(manager, "store_result", store)
    monkeypatch.setattr(manager, "start_tool", begin)
    return calls, effects, ends, event


def _assert_done(calls, effects, action, event, *, starts=("decide", "end-2"), count=2):
    rid = calls[0]
    manager = agent._runs()
    _tick()
    _tick()
    assert len(calls) == count and set(calls) == {rid} and not effects
    assert manager.manifest(rid)["status"] == "done"
    journal = list(manager.iter_events(rid, strict=True))
    assert [e["call_id"] for e in journal if e["kind"] == "tool_started"] == list(starts)
    assert not manager.outstanding_tools(rid)
    row = work.read(agent.BASE, ROOT)
    assert row["author_phase"] == work.CHOICES[action]
    assert sum(e["action"] == action for e in row["history"]) == 1
    assert row["claim"] is None and row["delivery_state"] == "settled"
    assert event["dedup_key"] not in _pending()
    assert not any(e["kind"] == "tool_started" and e["tool"].startswith("telegram.") for e in journal)


@pytest.mark.parametrize("action", ["block", "defer", "drop", "finish", "continue"])
def test_decision_then_explicit_native_end(pump, monkeypatch, action):
    calls, effects, ends, event = _setup(monkeypatch, action)
    _tick()
    _assert_done(calls, effects, action, event)
    assert ends == ["ok"]


def test_legacy_text_and_own_stop(pump, monkeypatch):
    calls, effects, ends, event = _setup(monkeypatch, "block", shape="text")
    _tick()
    _assert_done(calls, effects, "block", event, starts=("decide",))
    assert ends == []


def test_invalid_end_is_refused_then_corrected(pump, monkeypatch):
    calls, effects, ends, event = _setup(monkeypatch, "block", shape="repair")
    _tick()
    _assert_done(calls, effects, "block", event, starts=("decide", "end-2", "end-3"), count=3)
    assert ends == ["refused", "ok"]


@pytest.mark.parametrize("shape", ["send", "worker", "write", "wrapper", "mixed", "mixed_reverse"])
def test_close_is_not_action_authority(pump, monkeypatch, shape):
    calls, effects, ends, event = _setup(monkeypatch, "block", shape=shape)
    _tick()
    assert len(calls) == 2 and not effects and not ends
    rid = calls[0]
    assert [e["tool"] for e in agent._runs().iter_events(rid, strict=True)
            if e["kind"] == "tool_started"] == ["coding_session"]
    assert agent._runs().manifest(rid)["status"] != "done"
    assert work.read(agent.BASE, ROOT)["author_phase"] == "blocked"


@pytest.mark.parametrize("boundary", ["pending_decision", "decision_result", "decision_checkpoint", "pending", "accepted", "checkpoint"])
@pytest.mark.parametrize("action", ["block", "finish", "defer", "drop"])
def test_exact_recovery_without_reissuing_decision_or_delivery(pump, monkeypatch, action, boundary):
    calls, effects, _, event = _setup(monkeypatch, action, interrupt=boundary)
    with pytest.raises(Crash):
        _tick()
    rid = calls[0]
    work_loop.release(rid)
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    manager.transition(rid, "paused", expected="running",
                       reason="process restarted; no uncertain side effect observed")
    plan = run_resume.plan_resume(manager, rid)
    assert plan.kind in ("continue_checkpoint", "replay_model_tool_response"), plan.reason
    agent.resume_durable_run(rid)
    _assert_done(calls, effects, action, event)


def test_outstanding_end_turn_requires_reconciliation_even_if_marked_read_only(pump, monkeypatch):
    calls, effects, ends, _ = _setup(monkeypatch, "block", interrupt="outstanding")
    with pytest.raises(Crash):
        _tick()
    rid = calls[0]
    work_loop.release(rid)
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    manager.transition(rid, "paused", expected="running",
                       reason="process restarted; no uncertain side effect observed")
    plan = run_resume.plan_resume(manager, rid)
    assert plan.kind == "in_doubt" and not plan.auto_resume
    assert set(manager.outstanding_tools(rid)) == {"end-2"}
    assert not effects and not ends and len(calls) == 2


@pytest.mark.parametrize("change", ["forge", "events", "pilot", "panic", "autonomy", "pause",
                                    "new_revision", "old_state", "claim", "proof", "source",
                                    "foreign_drop", "uncertain", "quiet"])
def test_stop_or_changed_evidence_denies_intent(pump, monkeypatch, change):
    def mutate(ctx, row, manager):
        if change == "forge":
            _write(forge.TASKS_DIR / ROOT / "control.json", {"action": "stop"})
        elif change in ("events", "pilot"):
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS" if change == "events" else "PRAXIS_LINKED_WORK", "off")
        elif change == "panic":
            (agent.BASE / "memory/.panic").touch()
        elif change == "autonomy":
            _write(agent.BASE / "memory/.control/autonomy-paused.json", {})
        elif change == "pause":
            manager.request_pause(ctx.run_id, actor="owner")
        elif change == "new_revision":
            work._save(agent.BASE, row, "republication")
        elif change == "foreign_drop":
            _decision("drop")
        elif change == "source":
            (forge.TASKS_DIR / ROOT / "agents/agent-00001fa5/result.json").unlink()
        else:
            if change == "claim":
                row["claim"]["version"] += 1
            if change == "proof":
                row["claim"]["proof"]["output_sha256"] = "0" * 64
            if change == "old_state":
                row["claim"].pop("close_only")
            if change == "uncertain":
                work.hold(row, "uncertain", row["claim"]["keys"])
            if change == "quiet":
                row["results"][row["claim"]["keys"][0]]["muted"] = True
            path = work._location(agent.BASE, ROOT) / "TASK.md"
            _, body = work.work_store._parse(path.read_text(encoding="utf-8"))
            path.write_text(work.work_store._dump(dict(row, state_sha256=work.digest(row)), body),
                            encoding="utf-8")
    calls, effects, ends, _ = _setup(monkeypatch, "block", mutate=mutate)
    _tick()
    assert len(calls) == 2 and not effects and not ends
    manager = agent._runs()
    assert manager.manifest(calls[0])["status"] != "done"
    assert not any(e.get("tool") == "end_turn" and e["kind"] == "tool_started"
                   for e in manager.iter_events(calls[0], strict=True))


@pytest.mark.parametrize("at", ["late_stop", "dispatch", "commit"])
def test_stop_after_intent_never_accepts_end(pump, monkeypatch, at):
    calls, effects, ends, _ = _setup(monkeypatch, "block", interrupt=at)
    manager = agent._runs()
    original = manager.commit_linked_end
    trace = agent._tool_trace_event
    def stop():
        _write(forge.TASKS_DIR / ROOT / "control.json", {"action": "stop"})
    def before_commit(*a, **kw):
        stop()
        return original(*a, **kw)
    def after_trace(kind, **kw):
        value = trace(kind, **kw)
        if kind == "tool_dispatch" and len(calls) == 2:
            stop()
        return value
    if at == "commit":
        monkeypatch.setattr(manager, "commit_linked_end", before_commit)
    if at == "dispatch":
        monkeypatch.setattr(agent, "_tool_trace_event", after_trace)
    _tick()
    assert len(calls) == 2 and not effects and ends == ["refused"]
    assert manager.manifest(calls[0])["status"] != "done"


def test_recovery_rechecks_plan_and_blocks_nested_dispatch(pump, monkeypatch):
    calls, effects, ends, _ = _setup(monkeypatch, "block", interrupt="pending")
    with pytest.raises(Crash):
        _tick()
    rid = calls[0]
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    manager.transition(rid, "paused", expected="running",
                       reason="process restarted; no uncertain side effect observed")
    ctx = manager.context(rid)
    for check in (
        lambda: agent._check_linked_tool(ctx, manager),
        lambda: work_return.before_outbox(agent.BASE, ctx, manager,
                                           dict(tool="send_message", call_id="x", key="y")),
    ):
        with pytest.raises(work.Conflict):
            check()
    plan = run_resume.plan_resume(manager, rid)
    plan.model_output["blocks"][0]["input"]["note"] = "substituted"
    with pytest.raises((work.Conflict, agent.DurableExecutionError, ValueError)):
        agent._AgentResumeRuntime(plan)
    assert manager.manifest(rid)["status"] == "paused" and not effects and not ends
    with run_context.bind_run(ctx):
        token = agent._TOOL_EXECUTION.set(dict(run_id=rid, call_id="hand-inner",
                                                tool="end_turn", args={"outcome": "done"}))
        try:
            assert not work_closing.execution_request(agent.current_tool_execution(), ctx,
                                                      "end_turn", {"outcome": "done"})
            assert not work_loop.finished(rid)
        finally:
            agent._TOOL_EXECUTION.reset(token)


def test_ordinary_forge_without_pilot(pump, monkeypatch):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    _publish(OTHER, 8181)
    _tick()
    _tick()
    assert len(pump) == 1 and work_return.MARK not in pump[0][2]
    assert agent._runs().manifest(pump[0][0])["status"] == "done"
