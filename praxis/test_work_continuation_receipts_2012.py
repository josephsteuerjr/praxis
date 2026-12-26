"""Review and verification outcomes use the same active-run supplement contract."""
import json
import types

import pytest
from unittest.mock import patch

import agent
import forge_review
import keat_live
import run_context
import work_lifecycle as work
import work_receipts as receipts
import test_work_lifecycle_1612 as helpers
import test_work_receipts_1612 as fixtures
from test_work_continuation_1912 import (_Model, _opening, _say, _same_prefix, _supplements_in,
                                       _inputs, _tool)
from test_work_pump_1612 import pump, _pending, _publish, _tick, ROOT as PUMP_ROOT


REAL_VOICE = helpers.agent._voice


@pytest.mark.parametrize("kind", ["review", "verify"])
def test_review_and_verify_join_active_run(pump, monkeypatch, kind, request):
    case = helpers.Work("test_actual_worker_event_and_repair_return_once")
    # This manually constructed TestCase has no unittest runner to restore its patches.
    request.addfinalizer(case.doCleanups)
    case.setUp()
    case.root = case.tasks / fixtures.ROOT
    case.child = case.tasks / fixtures.CHILD
    case.review = case.root / "reviews" / fixtures.RID
    case.review_event = types.MethodType(fixtures.ReceiptTest.review_event, case)
    case.start()
    case.record()
    late = {}

    def opening(model):
        if kind == "review":
            event = fixtures.ReceiptTest.review_event(case, verdict="clear")
            fact = receipts.resolve(case.base, event)
            task, unit = fixtures.CHILD, fixtures.CRITICS[0]
        else:
            fixtures.ReceiptTest.verification(case)
            event = None
            fact = receipts.recover(case.base, fixtures.STAND, fixtures.VID)
            task, unit = fixtures.STAND, fixtures.VID
        args = dict(kind="wake", goal="Inspect", after_forge_task=task,
                    after_forge_agent=unit)
        with helpers.bound(run_context.current_run(required=True), "remind_self", args,
                           "late-" + kind):
            agent.tool_remind_self(**args)
        if kind == "review":
            forge_review.tick()
        model.late.append((event, fact))
        late.update(fact=fact)
        return _tool("coding_session", "inspect", action="status", task_id=fixtures.ROOT)

    model = _Model(opening, lambda m: _say("Checked both results."))
    with patch.object(agent, "_voice", REAL_VOICE), patch.object(agent.llm, "chat", model):
        case.pump()
        case.pump()

    assert len(model.requests) == 2
    one, two = model.requests
    _same_prefix(one, two)
    rid = one["run_id"]
    fact = late["fact"]
    lines = _supplements_in(two["messages"])
    assert len(lines) == 1
    bundle = json.loads(lines[0][len("[linked Forge receipts v1 supplement] "):])
    assert bundle["keys"] == [fact["key"]]
    assert bundle["outcomes"][0]["sha256"] == fact["result_sha"]
    row = work.read(case.base, fixtures.ROOT)
    assert row["claim"] is None and not row.get("reconciliation")
    assert row["results"][fact["key"]]["shown"]["run_id"] == rid
    assert row["results"][fact["key"]]["shown"]["call_id"] == _inputs(rid)[1][0]["call_id"]
    assert row["results"][fact["key"]]["settled"] == rid
    assert not _pending()
    case.pump()
    assert len(model.requests) == 2


def test_supplement_also_survives_keat_served_path(pump, monkeypatch, tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(dict(schema="keat.capture-policy.v1", namespace="test",
        root=str(tmp_path), enrollments=[dict(stream="1", mode="owner", capture=dict(
            issuer="explicit-admin", policy_revision="p1", audience=["owner"],
            transfer="none", presence_hidden=False))])))
    monkeypatch.setenv("PRAXIS_KEAT_CAPTURE", "on")
    monkeypatch.setenv("PRAXIS_KEAT_CAPTURE_POLICY", str(policy))
    monkeypatch.setenv("PRAXIS_KEAT", "serve")
    monkeypatch.setenv("PRAXIS_KEAT_MODES", "owner")
    monkeypatch.setenv("PRAXIS_KEAT_STREAMS", "1")

    def captured_voice(seed, history, *args, **kwargs):
        state = keat_live.capture_turn(
            types.SimpleNamespace(chat_id=1, is_dm=True, owner=True), seed, history)
        assert state is not None
        token = agent._KEAT_CAPTURE_STATE.set(state)
        try:
            return REAL_VOICE(seed, history, *args, **kwargs)
        finally:
            agent._KEAT_CAPTURE_STATE.reset(token)

    first, first_fact = _publish(PUMP_ROOT, 701, awaited=True)
    model = _Model(_opening(702), lambda m: _say("Checked both results."))
    with patch.object(agent, "_voice", captured_voice), patch.object(agent.llm, "chat", model):
        _tick()
    state = work.read(agent.BASE, PUMP_ROOT)
    previous = next(e["claim"] for e in reversed(state["history"]) if e.get("claim"))
    manifest = agent._runs().manifest(previous["run_id"])
    journal = list(agent._runs().iter_events(previous["run_id"], strict=True))
    assert model.requests, (state["phase"], manifest.get("status"),
                            manifest.get("terminal"), journal[-3:])
    assert len(model.requests) == 2
    one, two = model.requests
    _same_prefix(one, two)
    assert len(_supplements_in(two["messages"])) == 1
    row = work.read(agent.BASE, PUMP_ROOT)
    assert row["claim"] is None
    assert row["results"][model.late[0][1]["key"]]["shown"]["run_id"] == one["run_id"]
    assert not _pending()
    receipts = [value.get("keat", {}) for _, value in _inputs(previous["run_id"])]
    assert receipts and all(receipt.get("served") is True for receipt in receipts)
    assert not [event for event in journal if event["kind"] == "model_input_fallback"]
