"""Regression checks for linked presentation, control and text continuation."""
import copy
import json

import pytest

import agent
import run_context
import run_resume
import work_return
from test_work_continuation_1912 import (_Model, _arrives, _card, _opening, _say, _status, _tool)
from test_work_pump_1612 import ROOT, _initial_profile, _pending, _publish, _tick, pump


@pytest.mark.parametrize("profile", [False, True])
@pytest.mark.parametrize("hand", [False, True])
@pytest.mark.parametrize("interrupt_wake", [False, True])
def test_wait_after_supplement_wakes_once_in_same_run(pump, monkeypatch, profile, hand, interrupt_wake):
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "on")
    monkeypatch.setenv("PRAXIS_WORK_WAIT_FLOOR_SEC", "0")
    monkeypatch.setenv("PRAXIS_CHAT_REPLY_HAND", "on" if hand else "off")
    if profile:
        _initial_profile(monkeypatch)
    _publish(ROOT, 8100, awaited=True)
    marker = "Check report 8101"
    model = _Model(_opening(8101),
                   lambda m: _tool("task_control", "wait", action="wait", wake_on=marker),
                   lambda m: _tool("task_control", "finish", action="done", evidence="Report checked"))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    manager = agent._runs()
    rid = model.requests[0]["run_id"]
    assert manager.manifest(rid)["status"] == "paused"
    assert len(model.requests) == 2 and len(_pending()) == 2
    plan = run_resume.plan_resume(manager, rid)
    assert plan.kind == "continue_checkpoint" and plan.auto_resume
    assert plan.checkpoint["work_loop"]["control"] is None
    if interrupt_wake:
        # The due wait has already been consumed. Simulate another process
        # loss after the lease but before the next request is persisted.
        manager.resume(rid, actor="test-wake", reason="waking", expected_revision=plan.revision)
        assert any(event["to"] == "paused" for event in manager.recover(run_ids=[rid]))
        retry = run_resume.plan_resume(manager, rid)
        assert retry.auto_resume and retry.checkpoint == plan.checkpoint, retry.reason
    agent.resume_durable_run(rid)
    assert manager.manifest(rid)["status"] == "done"
    assert marker in str(model.requests[2]["messages"][-1])
    _tick()
    _tick()
    assert [req["run_id"] for req in model.requests] == [rid] * 3
    assert not _pending()


@pytest.mark.parametrize("awaited", [False, True])
def test_explicit_poll_has_its_own_key_even_without_a_wake(pump, monkeypatch, awaited):
    _, a = _publish(ROOT, 8110, awaited=True)
    results = []

    def first(model):
        fact = _arrives(model, 8111) if awaited else _publish(ROOT, 8111)[1]
        results.append(fact)
        return _tool("coding_agent", "poll", action="poll", task_id=ROOT, agent_id=fact["agent_id"])

    model = _Model(first, lambda m: _say("Read."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    _tick()
    assert len(model.requests) == 2 and not _pending()
    row = _card()
    key = results[0]["key"]
    assert key in str(model.requests[1]["messages"])
    assert work_return.presentation_valid(agent._runs(), row, key)
    misplaced = copy.deepcopy(row)
    misplaced["results"][key]["fact"] = a
    assert not work_return.presentation_valid(agent._runs(), misplaced, key)


def test_answered_poll_is_only_history_on_later_timeout(pump, monkeypatch):
    # A terminal lost answer in Hélène means the last durable road attempt.
    import run_patience
    monkeypatch.setattr(run_patience, "next_road_attempt", lambda events: run_patience.ROAD_RETRY_LIMIT)
    _publish(ROOT, 8120, awaited=True)

    def first(model):
        fact = _arrives(model, 8121)
        return _tool("coding_agent", "poll", action="poll", task_id=ROOT, agent_id=fact["agent_id"])

    def timeout(model):
        assert len(model.requests) == 3
        raise TimeoutError("third call lost")

    model = _Model(first, lambda m: _status(), timeout, lambda m: _say("Read C."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    _tick()
    assert not _card().get("reconciliation")
    _, later = _publish(ROOT, 8122, awaited=True)
    _tick()
    _tick()
    assert len(model.requests) == 4 and not _pending()
    assert later["key"] in str(model.requests[3]["messages"])
    assert model.requests[3]["run_id"] != model.requests[0]["run_id"]


def test_start_for_another_call_is_not_a_matching_start(pump, monkeypatch):
    _, fact = _publish(ROOT, 8130, awaited=True)
    model = _Model(lambda m: _say("Read."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    manager = agent._runs()
    key = fact["key"]
    row = _card()
    cid = row["results"][key]["shown"]["call_id"]
    assert work_return.presentation_valid(manager, row, key)
    events = manager.iter_events

    def wrong_id(*args, **kwargs):
        for event in events(*args, **kwargs):
            if event["kind"] == "model_started" and event.get("call_id") == cid:
                event = dict(event, call_id="unrelated")
            yield event

    monkeypatch.setattr(manager, "iter_events", wrong_id)
    assert not work_return.presentation_valid(manager, row, key)


@pytest.mark.parametrize("keat", [False, True])
@pytest.mark.parametrize("mode", ["valid", "duplicate", "old-tape", "iteration", "used", "empty-note"])
def test_same_assistant_text_still_needs_the_whole_new_tape(pump, keat, mode):
    manager = agent._runs()
    ctx = run_context.RunContext.create(kind="task_window", goal="Check reports",
                                        principal_id="praxis:self", scope="owner")
    rid = ctx.run_id
    manager.create(ctx, "Review")
    manager.transition(rid, "running")
    answer = dict(type="text", text="Still checking")
    note = dict(type="text", text="Continue")
    messages = [dict(role="user", content="Check reports")]
    points = []
    for turn in (1, 2):
        cid = f"model-{turn}"
        request = dict(system="system", tools=[], messages=messages)
        if keat:
            request.update(keat_economy_legacy_messages=messages,
                           messages=[dict(role="user", content=f"view {turn}")])
        manager.store_result(rid, json.dumps(request), name="model-input",
                             event_kind="model_input", call_id=cid, media_type="application/json")
        manager.append_event(rid, "model_started", call_id=cid)
        output = dict(text=answer["text"], blocks=[answer], stop_reason="end_turn")
        manager.store_result(rid, json.dumps(output), name="model-output",
                             event_kind="model_output", call_id=cid, media_type="application/json")
        messages = messages + [dict(role="assistant", content=[answer]), dict(role="user", content=[note])]
        checkpoint = dict(schema=run_resume.CHECKPOINT_SCHEMA, system="system", tools=[], outbound=[],
                          messages=messages, iteration=turn,
                          work_loop=dict(schema="praxis.work-loop-state.v1", used=turn))
        if turn == 2:
            if mode == "duplicate":
                checkpoint = points[0]
            elif mode == "old-tape":
                checkpoint["messages"] = points[0]["messages"]
            elif mode == "iteration":
                checkpoint["iteration"] = 1
            elif mode == "used":
                checkpoint["work_loop"]["used"] = 1
            elif mode == "empty-note":
                messages[-1]["content"] = []
        points.append(checkpoint)
        manager.store_result(rid, json.dumps(checkpoint), name="tool-loop-checkpoint",
                             event_kind="run_checkpoint", call_id=f"checkpoint-{turn}",
                             media_type="application/json")
    manager.transition(rid, "paused", reason="process restarted; no uncertain side effect observed")
    plan = run_resume.plan_resume(manager, rid)
    if mode == "valid":
        assert plan.kind == "continue_checkpoint" and plan.auto_resume, plan.reason
        assert plan.checkpoint["messages"] == messages
    else:
        assert plan.kind == "blocked" and not plan.auto_resume, plan.reason
