"""Compatible arrivals extend an active linked run without duplicate work."""
import copy
import json

import pytest

import agent
import forge
import run_context
import run_manager
import run_resume
import work_lifecycle as work
import work_loop
import work_receipts
import work_return
from core import events
from test_work_pump_1612 import (pump, _publish, _tick, _pending, _write, _decision,
                                 _initial_profile, _root, ROOT, OTHER)


def test_arrival_between_model_calls_joins_same_run(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 701, awaited=True)
    second, second_fact = None, None
    calls = []

    def model(*args, **kwargs):
        nonlocal second, second_fact
        ctx = run_context.current_run(required=True)
        calls.append((ctx.run_id, kwargs["messages"]))
        if len(calls) == 1:
            second, second_fact = _publish(ROOT, 702)
            args = dict(kind="wake", goal="Inspect", after_forge_task=ROOT,
                        after_forge_agent=second_fact["agent_id"])
            request = dict(tool="remind_self", args=args)
            work.wait(agent.BASE, second_fact,
                      dict(request, model_request=request, run_id=ctx.run_id,
                           call_id="late-wait"),
                      ctx, goal="Inspect", available=True)
            block = dict(type="tool_use", id="inspect", name="coding_session",
                         input=dict(action="status", task_id=ROOT))
            return agent.llm.LLMResponse(stop_reason="tool_use", blocks=[block])
        return agent.llm.LLMResponse(stop_reason="end_turn",
                                     blocks=[dict(type="text", text="Checked both results.")])

    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    assert len(calls) == 2, f"a second run was created: {calls}"
    rid, first_input = calls[0]
    assert {rid} == {run for run, _ in calls}, calls
    second_input = calls[1][1]
    assert second_fact["key"] in json.dumps(second_input, ensure_ascii=False), \
        "the late result is absent from the next model input"
    assert second_input[:len(first_input)] == first_input, \
        "the previous provider input was rebuilt instead of preserved"
    row = work.read(agent.BASE, ROOT)
    assert row["results"][first_fact["key"]]["shown"]["run_id"] == rid, \
        "the initial result lost its original presentation"
    assert row["results"][second_fact["key"]]["shown"]["run_id"] == rid, \
        "the late result was not presented in the active run"
    assert not _pending()
    _tick()
    assert len(calls) == 2, "the settled result opened another run"


# ---------------------------------------------------------------------------
# The supplement contract. A result of the same work that arrives between two
# model calls of the active run joins THAT run once: the card saves it, bound to
# one call, before the input of that call exists; the input then carries it as
# one new line after the untouched prefix. Every earlier input, the first
# bundle, its wakes and the checkpoint v2 stay what they were.
# ---------------------------------------------------------------------------

SUPPLEMENT = "[linked Forge receipts v1 supplement] "
THIRD = "code-0ddba110"
PAUSED_RUN = "process restarted; no uncertain side effect observed"


class Crash(BaseException):
    """The process dies here. Like a real crash, this is not an `Exception`."""


def _tool(name, call_id, **args):
    return agent.llm.LLMResponse(stop_reason="tool_use",
                                 blocks=[dict(type="tool_use", id=call_id, name=name, input=args)])


def _say(text):
    return agent.llm.LLMResponse(stop_reason="end_turn", blocks=[dict(type="text", text=text)])


def _status(call_id="inspect"):
    return _tool("coding_session", call_id, action="status", task_id=ROOT)


def _await_in_run(fact, call=None):
    """She registers the wait for `fact` from inside her active private run."""
    ctx = run_context.current_run(required=True)
    call = call or "late-wait-" + fact["agent_id"]
    args = dict(kind="wake", goal="Inspect", after_forge_task=fact["task_id"],
                after_forge_agent=fact["agent_id"])
    request = dict(tool="remind_self", args=args)
    work.wait(agent.BASE, fact, dict(request, model_request=request, run_id=ctx.run_id, call_id=call),
              ctx, goal="Inspect", available=True)


class _Model:
    """Scripted provider. Keeps a deep copy of every request it really received."""

    def __init__(self, *script):
        self.script, self.requests, self.late = list(script), [], []

    def __call__(self, *args, **kwargs):
        ctx = run_context.current_run(required=True)
        step = len(self.requests)
        self.requests.append(dict(run_id=ctx.run_id, wakes=tuple(agent._model_wake_keys()),
                                  system=copy.deepcopy(kwargs["system"]),
                                  tools=copy.deepcopy(kwargs.get("tools")),
                                  messages=copy.deepcopy(kwargs["messages"])))
        return self.script[step](self)


def _arrives(model, number=702, **publish):
    """A second awaited result of the same work arrives during the opening call."""
    event, fact = _publish(ROOT, number, **publish)
    _await_in_run(fact)
    model.late.append((event, fact))
    return fact


def _arrives_without_publication(model, number):
    """The worker finished and its files are on disk; its journal row was lost."""
    uid = f"agent-{number:08x}"
    unit = forge.TASKS_DIR / ROOT / "agents" / uid
    request = dict(task_id=ROOT, id=uid, role="worker", created="2026-12-16T00:01:00Z", root="/offline")
    assignment = _write(unit / "request.json", request)
    result = dict(status="done", finished="2026-12-16T00:02:00Z", role="worker",
                  generation=f"{number:032x}", result="untrusted-body-" + uid)
    sha = _write(unit / "result.json", result)
    _write(unit / "checkpoint.json", dict(next_boundary="settled", task_id=ROOT, unit_id=uid,
           generation=result["generation"], request_sha256=assignment, result_sha256=sha))
    fact = work_receipts.lookup(agent.BASE, ROOT, uid)
    _await_in_run(fact, call="late-wait-" + uid)
    model.late.append((None, fact))


def _opening(number=702, **publish):
    def step(model):
        _arrives(model, number, **publish)
        return _status()
    return step


def _inputs(run_id, manager=None):
    """Saved model inputs of a run in journal order, each read back through its digest."""
    manager = manager or agent._runs()
    path = work_return._dir_state(manager, run_id)
    return [(event, work_return._artifact(path, event))
            for event in manager.iter_events(run_id, strict=True) if event["kind"] == "model_input"]


def _text_lines(messages, mark):
    """Complete user text lines that start with `mark`, in tape order."""
    out = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        for block in ([content] if isinstance(content, str) else content or []):
            if isinstance(block, dict):
                block = block.get("text") if block.get("type") in ("text", "input_text") else None
            out += [line.removeprefix("> ") for line in (block or "").split("\n")
                    if line.removeprefix("> ").startswith(mark)]
    return out


def _supplements_in(messages):
    return _text_lines(messages, SUPPLEMENT)


def _only(lines):
    assert len(lines) == 1, f"expected exactly one supplement line, found {len(lines)}: {lines}"
    return lines[0]


def _card():
    return work.read(agent.BASE, ROOT)


def _supplement_history(row):
    return [entry for entry in row["history"] if entry["action"] == "supplement"]


def _finished_claim(row, run_id):
    return next(entry["claim"] for entry in reversed(row["history"])
                if (entry.get("claim") or {}).get("run_id") == run_id)


def _write_card(row):
    """Her own file, her own edit: a changed card with a valid fingerprint."""
    path = work._location(agent.BASE, ROOT) / "TASK.md"
    _, body = work.work_store._parse(path.read_text(encoding="utf-8"))
    path.write_text(work.work_store._dump(dict(row, state_sha256=work.digest(row)), body),
                    encoding="utf-8")


def _restart(monkeypatch, run_id):
    """The process comes back with no memory of the turn; the run waits where it died."""
    work_loop.release(run_id)
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    monkeypatch.setattr(work_return, "_SUPPLIED", {})
    manager.transition(run_id, "paused", expected="running", reason=PAUSED_RUN)
    return manager


def _acks(monkeypatch):
    """Every publication acknowledgement the pass asks for, in order."""
    seen, mark = [], events.mark_forge_publications

    def count(ids, **kwargs):
        seen.append(sorted(ids))
        return mark(ids, **kwargs)

    monkeypatch.setattr(events, "mark_forge_publications", count)
    return seen


def _flat(seen):
    return [publication for call in seen for publication in call]


def _same_prefix(one, two):
    assert one["run_id"] == two["run_id"], "the late result opened another run"
    assert two["messages"][:len(one["messages"])] == one["messages"], \
        "the previous provider input was rebuilt instead of preserved"
    assert (one["system"], one["tools"]) == (two["system"], two["tools"]), \
        "the frame or the hands were rebuilt for the active run"


def test_supplement_is_saved_before_its_input_and_joins_that_one_call(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 601, awaited=True)
    manager = agent._runs()
    store, cards = manager.store_result, []

    def persist(run_id, data, **kwargs):
        if kwargs.get("event_kind") == "model_input":
            cards.append((run_id, kwargs["call_id"], _card()))
        return store(run_id, data, **kwargs)

    monkeypatch.setattr(manager, "store_result", persist)
    model = _Model(_opening(602), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    one, two = model.requests
    event, late = model.late[0]
    key, rid = late["key"], one["run_id"]
    _same_prefix(one, two)
    # The turn's own wake set is the first bundle's; only the saved input names more.
    assert one["wakes"] == two["wakes"] == (agent.forge_wake_key(first),)
    assert _supplements_in(one["messages"]) == []
    joined = two["messages"][len(one["messages"]):]
    assert [m["role"] for m in joined] == ["assistant", "user", "user"]
    assert joined[1]["content"][0]["tool_use_id"] == "inspect"
    assert _supplements_in([joined[1]]) == [] and len(joined[2]["content"]) == 1
    note = joined[2]["content"][0]
    line = _only(_supplements_in([joined[2]]))
    bundle = json.loads(line[len(SUPPLEMENT):])
    assert note["type"] == "text" and note["text"].split("\n")[-1] == line
    assert bundle["keys"] == [key] and bundle["root"] == ROOT and bundle["run_id"] == rid
    assert bundle["outcomes"][0]["sha256"] == late["result_sha"]
    assert late["agent_id"] in note["text"] and "отдельного хода по нему не будет" in note["text"].lower()

    # The card carried the supplement, bound to this very call, before its input was saved.
    mine = [card for card in cards if card[0] == rid]
    assert len(mine) == 2 and not mine[0][2]["claim"].get("supplements")
    saved, = mine[1][2]["claim"]["supplements"]
    assert saved["call_id"] == mine[1][1] and saved["keys"] == [key] and "proof" not in saved
    assert mine[1][2]["history"][-1]["action"] == "supplement"
    # Saved bytes: the first input is untouched, the second carries exactly the saved line.
    inputs = _inputs(rid)
    assert [event_["call_id"] for event_, _ in inputs] == [mine[0][1], mine[1][1]]
    assert [_supplements_in(value["messages"]) for _, value in inputs] == [[], [line]]
    assert work_return._exact_bundle(inputs[0][1]["messages"], mine[0][2]["claim"])
    assert work_return._exact_bundle(inputs[1][1]["messages"], mine[1][2]["claim"])
    original = mine[0][2]["claim"]["wakes"]
    assert [sorted(e["metadata"]["wake_keys_v1"]) for e, _ in inputs] == [
        sorted(original), sorted(original + [agent.forge_wake_key(event)])]

    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    entry, = _supplement_history(row)
    assert (entry["call_id"], entry["keys"], entry["new"], entry["reused"], entry["dropped"]) == (
        mine[1][1], [key], [key], 0, [])
    first_shown, late_shown = (row["results"][k]["shown"] for k in (first_fact["key"], key))
    assert first_shown["call_id"] == inputs[0][0]["call_id"]
    assert late_shown["call_id"] == inputs[1][0]["call_id"]
    assert first_shown != late_shown and {first_shown["run_id"], late_shown["run_id"]} == {rid}
    assert all(row["results"][k]["settled"] == rid for k in (first_fact["key"], key))
    assert agent._runs().manifest(rid)["status"] == "done"
    assert not _pending()
    _tick()
    assert len(model.requests) == 2, "a presented result opened another run"


def test_first_presentation_is_proven_by_the_journal_when_no_tool_captured_it(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 603, awaited=True)
    monkeypatch.setitem(agent.TOOL_IMPL, "coding_agent", lambda **kwargs: "offline poll")

    def opening(model):
        _arrives(model, 604)
        assert not _card()["claim"].get("proof")  # no tool has captured the first response yet
        return _tool("coding_agent", "poll", action="poll", task_id=ROOT,
                     agent_id=first_fact["agent_id"])

    model = _Model(opening, lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    one, two = model.requests
    key = model.late[0][1]["key"]
    _same_prefix(one, two)
    assert len(_supplements_in(two["messages"])) == 1 and not _supplements_in(one["messages"])
    inputs = _inputs(one["run_id"])
    row = _card()
    assert row["claim"] is None
    assert [row["results"][k]["shown"]["call_id"] for k in (first_fact["key"], key)] == [
        event["call_id"] for event, _ in inputs]
    assert not _pending()
    _tick()
    assert len(model.requests) == 2


@pytest.mark.parametrize("profile", ["plain", "checkpoint-v2"])
@pytest.mark.parametrize("crash", ["before_input", "after_input_before_start"])
def test_crash_before_dispatch_reuses_the_saved_supplement(pump, monkeypatch, profile, crash):
    if profile == "checkpoint-v2":
        _initial_profile(monkeypatch)
    first, first_fact = _publish(ROOT, 605, awaited=True)
    manager = agent._runs()
    store, saved_inputs = manager.store_result, []

    def die(run_id, data, **kwargs):
        if kwargs.get("event_kind") != "model_input":
            return store(run_id, data, **kwargs)
        saved_inputs.append(run_id)
        second = saved_inputs.count(run_id) == 2
        if second and crash == "before_input":
            raise Crash  # the supplement is saved, its input is not
        ref = store(run_id, data, **kwargs)
        if second:
            raise Crash  # the input is saved, but no intent to enter the provider
        return ref

    monkeypatch.setattr(manager, "store_result", die)
    model = _Model(_opening(606), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with pytest.raises(Crash):
        _tick()

    rid = model.requests[0]["run_id"]
    key = model.late[0][1]["key"]
    assert len(model.requests) == 1
    row = _card()
    assert row["claim"]["run_id"] == rid and row["claim"]["proof"]
    saved, = row["claim"]["supplements"]
    assert saved["keys"] == [key] and "proof" not in saved
    inputs = _inputs(rid)
    assert len(inputs) == (1 if crash == "before_input" else 2)
    assert (saved["call_id"] in {event["call_id"] for event, _ in inputs}) == (
        crash == "after_input_before_start")
    assert not any(e["kind"] == "model_started" and e.get("call_id") == saved["call_id"]
                   for e in manager.iter_events(rid, strict=True))

    manager = _restart(monkeypatch, rid)
    assert run_resume.plan_resume(manager, rid).kind == "continue_checkpoint"
    agent.resume_durable_run(rid)
    _tick()
    assert manager.manifest(rid)["status"] == "done"
    one, two = model.requests
    _same_prefix(one, two)
    inputs = _inputs(rid, manager)
    line = _only(_supplements_in(two["messages"]))
    assert line == SUPPLEMENT + saved["bundle"]
    orphan = int(crash == "after_input_before_start")  # an input that never left this process
    assert [_supplements_in(value["messages"]) for _, value in inputs] == (
        [[]] + [[line]] * (1 + orphan))
    bound = inputs[-1][0]["call_id"]
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    history = _supplement_history(row)
    assert [(e["call_id"], e["new"], e["reused"], e["dropped"]) for e in history] == [
        (saved["call_id"], [key], 0, []), (bound, [], 1, [])]
    reused, = _finished_claim(row, rid)["supplements"]
    assert reused["bundle"] == saved["bundle"] and reused["keys"] == saved["keys"]
    assert reused["call_id"] == bound and reused["wakes"] == saved["wakes"]
    shown = [row["results"][k]["shown"] for k in (first_fact["key"], key)]
    assert [p["call_id"] for p in shown] == [inputs[0][0]["call_id"], bound]
    assert {p["run_id"] for p in shown} == {rid} and all(
        row["results"][k]["settled"] == rid for k in (first_fact["key"], key))
    assert not _pending()
    _tick()
    assert len(model.requests) == 2, "a presented result opened another run"


def test_crash_after_its_model_input_never_presents_the_supplement_twice(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 607, awaited=True)
    script = _Model(_opening(608), lambda m: _say("Checked both results."))

    def die_inside_provider(*args, **kwargs):
        response = script(*args, **kwargs)
        if len(script.requests) == 2:
            raise Crash  # the request crossed the boundary; no output was saved
        return response

    monkeypatch.setattr(agent.llm, "chat", die_inside_provider)
    with pytest.raises(Crash):
        _tick()

    rid, key = script.requests[0]["run_id"], script.late[0][1]["key"]
    late = script.late[0][0]
    assert len(script.requests) == 2
    inputs = _inputs(rid)
    line = _only(_supplements_in(inputs[1][1]["messages"]))
    bound, = _card()["claim"]["supplements"]
    assert bound["call_id"] == inputs[1][0]["call_id"]  # already part of this run's history
    pending = {first["dedup_key"], late["dedup_key"]}

    manager = _restart(monkeypatch, rid)
    assert run_resume.plan_resume(manager, rid).kind == "continue_checkpoint"
    agent.resume_durable_run(rid)
    _tick()
    _tick()
    assert manager.manifest(rid)["status"] == "paused"
    assert len(script.requests) == 2, "an unconfirmed request was sent again"
    row = _card()
    assert row["reconciliation"] and row["claim"]["run_id"] == rid
    assert [s["call_id"] for s in row["claim"]["supplements"]] == [bound["call_id"]]
    assert row["results"][key]["shown"] is None and _pending() == pending

    # An explicit end of the run cannot turn an unseen response into a presentation.
    manager.transition(rid, "cancelled", expected="paused", reason="owner stopped the private run")
    _tick()
    row = _card()
    # A held card is left alone by the ordinary pass until she reconciles it.
    assert row["reconciliation"]["reason"] == "checkpoint has an unconfirmed model request"
    assert not row["results"][first_fact["key"]].get("settled") and _pending() == pending

    assert _decision("reconcile")["action"] == "reconcile"
    _tick()
    row = _card()
    assert row["reconciliation"]["reason"] == "unconfirmed supplement presentation"
    assert row["claim"]["run_id"] == rid and [s["call_id"] for s in row["claim"]["supplements"]] == [
        bound["call_id"]]
    assert row["results"][first_fact["key"]]["settled"] == rid  # the proven presentation stands
    assert row["results"][key]["shown"] is None and not row["results"][key].get("settled")
    assert len(script.requests) == 2
    _tick()
    # Nothing was shown twice: neither publication is acknowledged on a held card.
    assert len(script.requests) == 2 and _pending() == pending


def test_supplement_is_dropped_when_its_result_became_quiet_during_the_outage(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 609, awaited=True)
    _die_before_second_input(monkeypatch)
    model = _Model(_opening(610), lambda m: _say("Checked mine."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with pytest.raises(Crash):
        _tick()
    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    saved, = _card()["claim"]["supplements"]  # saved, but its request never left this process
    assert saved["keys"] == [late["key"]]
    work.observe(agent.BASE, late, quiet=True)  # reported inline elsewhere while she was down

    manager = _restart(monkeypatch, rid)
    agent.resume_durable_run(rid)
    _tick()
    _tick()
    assert manager.manifest(rid)["status"] == "done" and len(model.requests) == 2
    _same_prefix(*model.requests)
    assert _supplements_in(model.requests[1]["messages"]) == []
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    created, dropped = _supplement_history(row)
    inputs = _inputs(rid, manager)
    assert (created["new"], created["dropped"]) == ([late["key"]], [])
    assert created["call_id"] not in {event["call_id"] for event, _ in inputs}
    assert (dropped["reused"], dropped["new"], dropped["dropped"], dropped["call_id"]) == (
        0, [], [late["key"]], inputs[-1][0]["call_id"])
    assert row["results"][late["key"]]["shown"] is None and row["results"][late["key"]]["quiet"]
    assert row["results"][first_fact["key"]]["shown"]["run_id"] == rid
    assert not _pending()
    _tick()
    assert len(model.requests) == 2, "a result reported inline was presented again"


def test_results_of_other_work_never_join_this_run(pump, monkeypatch):
    _root(THIRD, linked=True)
    first, first_fact = _publish(ROOT, 621, awaited=True)

    def opening(model):
        _arrives(model, 622)
        _publish(OTHER, 623)                   # unlinked work: the ordinary turn
        _, foreign = _publish(THIRD, 624, awaited=True)  # another accepted task, awaited too
        model.foreign = foreign
        # Another run, or this run under another goal, owns nothing of this claim.
        current = run_context.current_run(required=True)
        forged = [run_context.RunContext.create(kind="task_window", goal=current.goal,
                                                principal_id="praxis:self", scope="owner"),
                  run_context.RunContext.create(run_id=current.run_id, kind="task_window",
                                                goal="forge-event: code-00000000 " + "0" * 64,
                                                principal_id="praxis:self", scope="owner")]
        for other in forged:
            assert (other.run_id, other.goal) != (current.run_id, current.goal)
            assert work_return.before_input(agent.BASE, other, agent._runs(), "intruder",
                                            agent.forge_wake_key) is None
        assert _supplement_history(_card()) == []
        return _status()

    model = _Model(opening, lambda m: _say("Checked mine."), lambda m: _say("ordinary"),
                   lambda m: _say("the other card"))
    monkeypatch.setattr(agent.llm, "chat", model)
    for _ in range(3):
        _tick()

    runs = [request["run_id"] for request in model.requests]
    rid = runs[0]
    assert len(model.requests) == 4 and runs[:2] == [rid, rid] and len(set(runs)) == 3
    mine = json.dumps([request["messages"] for request in model.requests[:2]], ensure_ascii=False)
    assert model.foreign["key"] not in mine and model.foreign["agent_id"] not in mine
    line = _only(_supplements_in(model.requests[1]["messages"]))
    assert json.loads(line[len(SUPPLEMENT):])["keys"] == [model.late[0][1]["key"]]
    entry, = _supplement_history(_card())
    assert entry["keys"] == [model.late[0][1]["key"]]
    assert all(_supplements_in(request["messages"]) == [] for request in model.requests[2:])
    foreign_input = next(request for request in model.requests[2:]
                         if model.foreign["agent_id"] in json.dumps(request["messages"]))
    assert work_return.MARK in json.dumps(foreign_input["messages"])
    other = work.read(agent.BASE, THIRD)
    assert other["claim"] is None and not _supplement_history(other)
    assert other["results"][model.foreign["key"]]["shown"]["run_id"] == foreign_input["run_id"] != rid
    assert not _pending()


def test_repeated_publication_and_repeated_boundary_add_no_second_supplement(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 625, awaited=True)
    seen = _acks(monkeypatch)

    def again(model):
        event, _ = model.late[0]
        for original in (first, event):
            # The same worker is published again under the same logical key.
            events.emit(original["kind"], original["source"], original["payload"],
                        dedup_key=original["dedup_key"])
        return _status("again")

    model = _Model(_opening(626), again, lambda m: _say("Checked once."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, late = model.requests[0]["run_id"], model.late[0][1]
    lines = [_supplements_in(request["messages"]) for request in model.requests]
    assert len(lines) == 3 and lines[0] == [] and len(lines[1]) == 1 and lines[2] == lines[1]
    _same_prefix(model.requests[0], model.requests[1])
    _same_prefix(model.requests[1], model.requests[2])
    entry, = _supplement_history(_card())
    assert entry["keys"] == [late["key"]]
    assert _card()["results"][late["key"]]["shown"]["call_id"] == _inputs(rid)[1][0]["call_id"]

    _tick()  # the ordinary pass observes the republications and acknowledges them too
    _tick()
    assert len(model.requests) == 3
    items = [_card()["results"][key] for key in (first_fact["key"], late["key"])]
    assert all(len(item["publications"]) == 2 for item in items)
    retired = _flat(seen)
    assert len(retired) == len(set(retired)) == 4
    assert set(retired) == {p for item in items for p in item["publications"]}
    assert not _pending()


@pytest.mark.parametrize("stop", ["defer_other", "defer_own", "block_own", "forge_stop", "panic",
                                  "autonomy", "pilot_off", "events_off", "reconciliation", "quiet"])
def test_paused_or_stopped_work_takes_no_supplement_until_permission(pump, monkeypatch, stop):
    first, first_fact = _publish(ROOT, 627, awaited=True)
    control = forge.TASKS_DIR / ROOT / "control.json"
    autonomy = agent.BASE / "memory/.control/autonomy-paused.json"
    panic = agent.BASE / "memory/.panic"
    own = stop in ("defer_own", "block_own")

    def opening(model):
        _arrives(model, 628, quiet=stop == "quiet")
        if own:
            row = _card()
            # The decision tool captures the first response first, which is one revision.
            return _tool("coding_session", "pause", action="work", task_id=ROOT, work=dict(
                action=stop[:-len("_own")],
                revision=row["revision"] + int(not row["results"][first_fact["key"]]["shown"]),
                reason="her own pause", next_move="wait for the owner"))
        if stop == "defer_other":
            assert _decision("defer")["phase"] == "deferred"
        elif stop == "forge_stop":
            _write(control, {"action": "stop"})
        elif stop == "panic":
            panic.touch()
        elif stop == "autonomy":
            _write(autonomy, {})
        elif stop == "pilot_off":
            monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
        elif stop == "events_off":
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        elif stop == "reconciliation":
            row = _card()
            work.hold(row, "manual check", list(row["results"]))
            _write_card(row)
        return _status()

    model = _Model(opening, lambda m: _say("closed without the late result"),
                   lambda m: _say("Checked alone."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    # Her own closing decision is still followed by its reply. In every other
    # case the next call is refused before the provider.
    calls = 2 if own or stop == "quiet" else 1
    assert len(model.requests) == calls and {r["run_id"] for r in model.requests} == {rid}
    sent = json.dumps([r["messages"] for r in model.requests], ensure_ascii=False)
    assert late["key"] not in sent and SUPPLEMENT not in sent
    row = _card()
    assert _supplement_history(row) == []
    first_proof = row["results"][first_fact["key"]]["shown"]
    if stop != "reconciliation":  # a held card records nothing until she reconciles it
        assert first_proof["call_id"] == _inputs(rid)[0][0]["call_id"] and first_proof["run_id"] == rid
    if own:
        assert agent._runs().manifest(rid)["status"] == "done"
        assert row["author_phase"] == work.CHOICES[stop[:-len("_own")]]
    _tick()
    assert len(model.requests) == calls, "a forbidden supplement was forced or opened another run"
    late_item = _card()["results"].get(late["key"], {})
    assert late_item.get("shown") is None
    if own or stop in ("defer_other", "quiet"):
        # Paused or already read: the publication is retained silently until she decides.
        assert late_item["muted"] and not _pending()
    elif stop == "reconciliation":
        assert _pending() == {event["dedup_key"], first["dedup_key"]}  # nothing settles while held
    else:
        assert _pending() == {event["dedup_key"]}  # waiting for a run of its own

    if stop == "quiet":
        # A result she already read inline is retained silently, never presented.
        for _ in range(3):
            _tick()
        assert len(model.requests) == 2 and not _pending()
        assert _supplement_history(_card()) == [] and _card()["results"][late["key"]]["quiet"]
        return

    if stop in ("defer_other", "defer_own", "block_own"):
        _decision("resume")
        assert _card()["author_phase"] == "active"
    elif stop == "forge_stop":
        _write(control, {"action": "resume"})
    elif stop == "panic":
        panic.unlink()
    elif stop == "events_off":
        monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    elif stop == "pilot_off":
        monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    elif stop == "autonomy":
        autonomy.unlink()
    else:
        assert _decision("reconcile")["action"] == "reconcile"
    for _ in range(3):
        _tick()

    # Only now does the late result get a run of its own, as a first bundle.
    alone = model.requests[-1]
    assert len(model.requests) == calls + 1 and alone["run_id"] != rid
    assert _supplements_in(alone["messages"]) == []
    assert work_return.MARK in json.dumps(alone["messages"])
    assert late["key"] in json.dumps(alone["messages"])
    row = _card()
    assert _supplement_history(row) == []
    assert row["results"][late["key"]]["shown"]["run_id"] == alone["run_id"]
    assert row["results"][first_fact["key"]]["shown"]["call_id"] == _inputs(rid)[0][0]["call_id"]
    assert not _pending()


def test_call_refused_after_its_input_leaves_the_result_to_a_separate_run(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 629, awaited=True)
    manager = agent._runs()
    store, saved = manager.store_result, []
    control = forge.TASKS_DIR / ROOT / "control.json"

    def stop_after_input(run_id, data, **kwargs):
        ref = store(run_id, data, **kwargs)
        if kwargs.get("event_kind") == "model_input":
            saved.append(run_id)
            if saved.count(run_id) == 2:
                _write(control, {"action": "stop"})  # after the input, before the provider
        return ref

    monkeypatch.setattr(manager, "store_result", stop_after_input)
    model = _Model(_opening(630), lambda m: _say("never reached"), lambda m: _say("Checked alone."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    inputs = _inputs(rid)
    assert len(inputs) == 2 and len(model.requests) == 1
    assert len(_supplements_in(inputs[1][1]["messages"])) == 1
    assert not _supplements_in(inputs[0][1]["messages"])
    journal = [e for e in agent._runs().iter_events(rid, strict=True)]
    refused = [e for e in journal if e.get("call_id") == inputs[1][0]["call_id"] and e["kind"] != "model_input"]
    assert refused[-1]["kind"] == "model_failed" and refused[-1]["linked_not_dispatched"] is True
    assert not any(e["kind"] == "model_output" and e.get("call_id") == inputs[1][0]["call_id"] for e in journal)
    assert agent._runs().manifest(rid)["status"] == "failed"
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    assert row["results"][first_fact["key"]]["settled"] == rid
    late_item = row["results"][late["key"]]
    assert late_item["shown"] is None and not late_item.get("settled") and not late_item["muted"]
    assert _pending() == {event["dedup_key"]}
    _tick()
    assert len(model.requests) == 1  # Forge is still paused
    _write(control, {"action": "resume"})
    _tick()

    alone = model.requests[-1]
    assert len(model.requests) == 2 and alone["run_id"] != rid
    assert _supplements_in(alone["messages"]) == []
    assert work_return.MARK in json.dumps(alone["messages"])
    assert late["key"] in json.dumps(alone["messages"])
    row = _card()
    assert row["results"][late["key"]]["shown"]["run_id"] == alone["run_id"]
    assert row["results"][late["key"]]["shown"]["call_id"] == _inputs(alone["run_id"])[0][0]["call_id"]
    assert row["results"][first_fact["key"]]["shown"]["run_id"] == rid
    assert len(_supplement_history(row)) == 1 and not _pending()


def test_result_whose_source_changed_is_not_supplemented_and_holds_nothing(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 648, awaited=True)

    def opening(model):
        late = _arrives(model, 649)
        unit = forge.TASKS_DIR / ROOT / "agents" / late["agent_id"]
        _write(unit / "result.json", dict(status="failed", finished="2026-12-16T00:03:00Z", role="worker",
                                           generation="f" * 32, result="replaced after the wait"))
        return _status()

    model = _Model(opening, lambda m: _say("Checked mine."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    one, two = model.requests
    event, late = model.late[0]
    _same_prefix(one, two)
    assert _supplements_in(two["messages"]) == [] and late["key"] not in json.dumps(two["messages"])
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation") and _supplement_history(row) == []
    assert row["results"][first_fact["key"]]["settled"] == one["run_id"]
    assert late["key"] not in row["results"]
    assert agent._runs().manifest(one["run_id"])["status"] == "done"
    assert _pending() == {event["dedup_key"]}  # left to the ordinary pass, as before
    _tick()
    assert len(model.requests) == 2 and _pending() == {event["dedup_key"]}


def test_result_whose_publication_was_lost_is_supplemented_from_the_disk(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 685, awaited=True)

    def opening(model):
        _arrives_without_publication(model, 686)
        return _status()

    model = _Model(opening, lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    one, two = model.requests
    row = _card()
    key, = set(row["results"]) - {first_fact["key"]}
    _same_prefix(one, two)
    line = _only(_supplements_in(two["messages"]))
    assert json.loads(line[len(SUPPLEMENT):])["keys"] == [key]
    assert row["claim"] is None and not row["waits"]
    entry, = _supplement_history(row)
    assert (entry["keys"], entry["dropped"]) == ([key], [])
    late_item = row["results"][key]
    assert late_item["publications"] == {} and late_item["settled"] == one["run_id"]
    assert late_item["shown"]["call_id"] == _inputs(one["run_id"])[1][0]["call_id"]
    assert late_item["shown"]["call_id"] == _inputs(one["run_id"])[1][0]["call_id"]
    assert not _pending()
    _tick()
    assert len(model.requests) == 2, "a result presented once was presented again"


def test_supplement_joins_after_a_text_only_response_too(pump, monkeypatch):
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "on")
    first, first_fact = _publish(ROOT, 650, awaited=True)

    def opening(model):
        _arrives(model, 651)
        return _say("Checked the first result.")       # no hand: the loop asks her to continue

    def close(model):
        return _tool("task_control", "close", action="done", summary="checked both",
                     evidence="both receipts read in this run")

    model = _Model(opening, close)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    one, two = model.requests
    rid, key = one["run_id"], model.late[0][1]["key"]
    _same_prefix(one, two)
    joined = two["messages"][len(one["messages"]):]
    assert [m["role"] for m in joined] == ["assistant", "user", "user"]
    assert "Продолжений израсходовано 1" in joined[1]["content"][0]["text"]
    line = _only(_supplements_in([joined[2]]))
    assert json.loads(line[len(SUPPLEMENT):])["keys"] == [key]
    assert agent._runs().manifest(rid)["status"] == "done"
    row = _card()
    assert row["claim"] is None and row["results"][key]["shown"]["run_id"] == rid
    assert row["results"][key]["shown"]["call_id"] == _inputs(rid)[1][0]["call_id"]
    assert not _pending()


def test_closing_decision_on_both_results_keeps_each_proof_and_acknowledges_once(pump, monkeypatch):
    monkeypatch.setenv("PRAXIS_CHAT_REPLY_HAND", "on")
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "off")
    monkeypatch.setenv("PRAXIS_TOOLS_POINTERS", "off")
    first, first_fact = _publish(ROOT, 652, awaited=True)
    seen = _acks(monkeypatch)

    def decide(model):
        event, late = model.late[0]
        keys = [first_fact["key"], late["key"]]
        row = _card()
        shown = [row["results"][key]["shown"] for key in keys]
        assert shown[0] and shown[0] != shown[1], "decided before both presentations were proved"
        # The decision tool captures the late response first, which is one revision.
        return _tool("coding_session", "decide", action="work", task_id=ROOT, work=dict(
            action="block", revision=row["revision"] + int(not shown[1]), results=keys,
            reason="checked both", next_move="await the owner"))

    model = _Model(_opening(653), decide,
                   lambda m: _tool("end_turn", "end", outcome="blocked", note="checked both"))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid = model.requests[0]["run_id"]
    event, late = model.late[0]
    assert len(model.requests) == 3 and {r["run_id"] for r in model.requests} == {rid}
    assert agent._runs().manifest(rid)["status"] == "done"
    inputs = _inputs(rid)
    line = _only(_supplements_in(model.requests[1]["messages"]))
    assert [_supplements_in(value["messages"]) for _, value in inputs] == [[], [line], [line]]
    row = _card()
    assert row["author_phase"] == "blocked" and row["claim"] is None
    entry = next(e for e in reversed(row["history"]) if e["action"] == "block")
    keys = [first_fact["key"], late["key"]]
    assert sorted(entry["results"]) == sorted(keys)
    proofs = [row["results"][key]["shown"] for key in keys]
    assert [p["call_id"] for p in proofs] == [inputs[0][0]["call_id"], inputs[1][0]["call_id"]]
    assert all(row["results"][key]["decision"] == entry["origin"]["call_key"] for key in keys)
    retired = _flat(seen)
    assert len(retired) == len(set(retired)) == 2 and set(retired) == {first["id"], event["id"]}
    assert not _pending()
    _tick()
    assert len(model.requests) == 3 and len(_flat(seen)) == 2


def test_a_swapped_proof_cannot_pass_for_the_late_result(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 654, awaited=True)
    model = _Model(_opening(655), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, key = model.requests[0]["run_id"], model.late[0][1]["key"]
    row = _card()
    manager = agent._runs()
    claim = _finished_claim(row, rid)
    inputs = [value for _, value in _inputs(rid, manager)]
    assert work_return._proof(manager, work_return._dir_state(manager, rid), claim) == claim["proof"]
    assert work_return._exact_bundle(inputs[0]["messages"], claim)
    assert work_return._exact_bundle(inputs[1]["messages"], claim)
    assert [p["call_id"] for p in (claim["proof"], claim["supplements"][0]["proof"])] == [
        event["call_id"] for event, _ in _inputs(rid, manager)]
    for key_ in (first_fact["key"], key):
        assert work_return._shown_valid(manager, row["results"][key_]["shown"])
        assert work_return.presentation_valid(manager, row, key_)

    # Each proof is bound to the call that carries its own line.
    swapped = copy.deepcopy(row)
    swapped["results"][key]["shown"] = swapped["results"][first_fact["key"]]["shown"]
    assert work_return.presentation_valid(manager, swapped, first_fact["key"])
    assert not work_return.presentation_valid(manager, swapped, key)
    assert work_return._shown_valid(manager, swapped["results"][key]["shown"])  # intact, another line
    relabelled = copy.deepcopy(row)
    relabelled["results"][key]["shown"] = dict(
        relabelled["results"][key]["shown"], call_id=relabelled["results"][first_fact["key"]]["shown"]["call_id"])
    assert not work_return.presentation_valid(manager, relabelled, key)


def test_a_swapped_proof_on_the_card_holds_the_late_result(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 656, awaited=True)

    def swap(model):
        # Her own file, her own edit: the late result is given the proof of the first one.
        row = _card()
        row["results"][model.late[0][1]["key"]]["shown"] = row["results"][first_fact["key"]]["shown"]
        _write_card(row)
        return _say("Checked both results.")

    model = _Model(_opening(657), swap)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    row = _card()
    assert row["reconciliation"]["reason"] == "different original response"
    assert row["claim"]["run_id"] == rid and not row["results"][late["key"]].get("settled")
    assert not any(e["action"] == "run_done" for e in row["history"])
    assert _pending() == {first["dedup_key"], event["dedup_key"]}  # a held card acknowledges nothing
    _tick()
    assert len(model.requests) == 2 and _pending() == {first["dedup_key"], event["dedup_key"]}


@pytest.mark.parametrize("tamper", ["missing", "doubled", "nested", "assistant", "wakes", "forged"])
def test_changed_supplement_input_is_refused_before_the_provider(pump, monkeypatch, tamper):
    first, first_fact = _publish(ROOT, 658, awaited=True)
    manager = agent._runs()
    save, seen = manager.store_result, []

    def substitute(run_id, data, **kwargs):
        if kwargs.get("event_kind") == "model_input":
            seen.append(run_id)
            if seen.count(run_id) == 2:
                value = json.loads(data)
                messages, claim = value["messages"], _card()["claim"]
                index = next(i for i, m in enumerate(messages) if _supplements_in([m]))
                note = messages[index]
                if tamper == "missing":
                    del messages[index]
                elif tamper == "doubled":
                    messages.append(copy.deepcopy(note))
                elif tamper == "nested":
                    messages[index] = dict(role="user", content=[dict(
                        type="tool_result", tool_use_id="inspect", content=note["content"][0]["text"])])
                elif tamper == "assistant":
                    messages[index] = dict(role="assistant", content=note["content"])
                elif tamper == "forged":
                    note["content"][0]["text"] += "\n" + SUPPLEMENT + claim["bundle"]
                else:
                    kwargs["metadata"] = dict(kwargs.get("metadata") or {}, wake_keys_v1=list(claim["wakes"]))
                data = json.dumps(value)
        return save(run_id, data, **kwargs)

    monkeypatch.setattr(manager, "store_result", substitute)
    model = _Model(_opening(659), lambda m: _say("never reached"), lambda m: _say("Checked alone."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    assert len(model.requests) == 1, "a changed supplement reached the provider"
    inputs = _inputs(rid)
    assert len(inputs) == 2 and agent._runs().manifest(rid)["status"] == "failed"
    tail = [e for e in agent._runs().iter_events(rid, strict=True)
            if e.get("call_id") == inputs[1][0]["call_id"] and e["kind"] != "model_input"]
    assert tail[-1]["kind"] == "model_failed" and tail[-1]["linked_not_dispatched"] is True
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    assert row["results"][first_fact["key"]]["shown"]["call_id"] == inputs[0][0]["call_id"]
    assert row["results"][late["key"]]["shown"] is None and _pending() == {event["dedup_key"]}
    _tick()  # never presented here: the ordinary path presents it alone, in a run of its own
    alone = model.requests[-1]
    assert len(model.requests) == 2 and alone["run_id"] != rid
    assert _supplements_in(alone["messages"]) == []
    assert late["key"] in json.dumps(alone["messages"]) and not _pending()


def test_inputs_and_claims_saved_without_supplements_stay_valid(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 660, awaited=True)
    model = _Model(lambda m: _status(), lambda m: _say("Checked one."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    # A run without a late arrival: no supplement anywhere, the previous contract untouched.
    rid, manager = model.requests[0]["run_id"], agent._runs()
    row = _card()
    finished = _finished_claim(row, rid)
    assert "supplements" not in finished and _supplement_history(row) == []
    assert work.claim_keys(finished) == finished["keys"] == [first_fact["key"]]
    assert work.claim_keys(None) == [] and work.claim_keys({}) == []
    inputs = _inputs(rid, manager)
    path = work_return._dir_state(manager, rid)
    assert all(_supplements_in(value["messages"]) == [] for _, value in inputs)
    assert work_return._exact_supplements(inputs[0][1]["messages"], [])
    assert work_return._proof(manager, path, finished) == finished["proof"]
    assert work_return._due(finished, work_return._calls(manager, rid), inputs[0][0]["call_id"]) == []
    assert work_return.presentation_valid(manager, row, first_fact["key"])

    # The same card, later, with a late arrival: the input saved before the supplement
    # is still exactly the proof of that run's first result.
    second, second_fact = _publish(ROOT, 661, awaited=True)
    model.script += [_opening(662), lambda m: _say("Checked both.")]
    _tick()
    later, last = model.requests[2], model.requests[3]
    _same_prefix(later, last)
    row = _card()
    claim = _finished_claim(row, later["run_id"])
    inputs = _inputs(later["run_id"], manager)
    path = work_return._dir_state(manager, later["run_id"])
    assert work_return._proof(manager, path, claim) == claim["proof"]
    assert claim["proof"]["call_id"] == inputs[0][0]["call_id"]
    line = _only(_supplements_in(last["messages"]))
    assert [_supplements_in(value["messages"]) for _, value in inputs] == [[], [line]]
    for key in (first_fact["key"], second_fact["key"], model.late[0][1]["key"]):
        assert work_return._shown_valid(manager, row["results"][key]["shown"])
        assert work_return.presentation_valid(manager, row, key)
    assert not _pending()


def test_changed_profile_between_calls_does_not_rebuild_the_active_run(pump, monkeypatch):
    _initial_profile(monkeypatch)
    first, first_fact = _publish(ROOT, 663, awaited=True)

    def opening(model):
        _arrives(model, 664)
        monkeypatch.setenv("PRAXIS_TOOLS_POINTERS", "on")  # a later run would be offered other hands
        return _status()

    model = _Model(opening, lambda m: _status("again"), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    one, two, three = model.requests
    rid = one["run_id"]
    _same_prefix(one, two)
    _same_prefix(two, three)
    manager = agent._runs()
    path = work_return._dir_state(manager, rid)
    inputs = [value for _, value in _inputs(rid, manager)]
    line = _only(_supplements_in(two["messages"]))
    assert [_supplements_in(value["messages"]) for value in inputs] == [[], [line], [line]]
    for field in ("system", "tools", "tool_profile"):
        assert inputs[0][field] == inputs[1][field] == inputs[2][field], field
    points = [(e, work_return._artifact(path, e)) for e in manager.iter_events(rid, strict=True)
              if e["kind"] == "run_checkpoint"]
    assert [value["iteration"] for _, value in points] == [0, 1, 2]
    initial = points[0][0]
    claim = _finished_claim(_card(), rid)
    assert sorted(initial["metadata"]["wake_keys_v1"]) == sorted(claim["wakes"])
    # A continuation point saved before the supplement carries none; one saved after it, exactly it.
    assert [_supplements_in(value["messages"]) for _, value in points] == [[], [], [line]]
    for _, value in points:
        for field in ("system", "tools", "tool_profile"):
            assert value[field] == inputs[0][field], field
    assert not _pending()


def test_each_model_call_reads_a_bounded_amount_of_history(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 665, awaited=True)

    def arrival(step):
        def opening(model):
            _arrives(model, 666 + step)
            return _status(f"inspect-{step}")
        return opening

    model = _Model(arrival(0), arrival(1), arrival(2), lambda m: _say("Checked all four."))
    cost, inside, call = [], [], agent._model_call
    artifact, journal = work_return._artifact, run_manager.RunManager.iter_events

    def read_artifact(*args, **kwargs):
        if inside:
            inside[-1]["inputs"] += 1
        return artifact(*args, **kwargs)

    def read_journal(self, *args, **kwargs):
        if inside:
            inside[-1]["journal"] += 1
        return journal(self, *args, **kwargs)

    def measured(system, messages, tools=None):
        # One whole model call: supplement boundary, saved input, admission, provider.
        entry = dict(inputs=0, journal=0)
        inside.append(entry)
        try:
            return call(system, messages, tools)
        finally:
            inside.pop()
            cost.append(entry)

    monkeypatch.setattr(work_return, "_artifact", read_artifact)
    monkeypatch.setattr(run_manager.RunManager, "iter_events", read_journal)
    monkeypatch.setattr(agent, "_model_call", measured)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    assert len(model.requests) == 4
    lines = [_supplements_in(request["messages"]) for request in model.requests]
    assert [len(each) for each in lines] == [0, 1, 2, 3]
    for earlier, later in zip(model.requests, model.requests[1:]):
        _same_prefix(earlier, later)
    # What one call reads does not grow with the supplements it already carries:
    # the fourth call, with three of them in history, costs exactly what the
    # third cost with two. Never more than one saved input per call.
    assert cost[2] == cost[3], cost
    assert all(entry["inputs"] == 1 for entry in cost), cost
    assert max(entry["journal"] for entry in cost) <= 6, cost
    rid = model.requests[0]["run_id"]
    row = _card()
    claim = _finished_claim(row, rid)
    assert [s["keys"] for s in claim["supplements"]] == [[fact["key"]] for _, fact in model.late]
    assert all(line == SUPPLEMENT + s["bundle"] for line, s in zip(lines[3], claim["supplements"]))
    assert [_supplements_in(value["messages"]) for _, value in _inputs(rid)] == [
        [], lines[3][:1], lines[3][:2], lines[3]]
    keys = [first_fact["key"]] + [fact["key"] for _, fact in model.late]
    assert [row["results"][key]["shown"]["call_id"] for key in keys] == [
        event["call_id"] for event, _ in _inputs(rid)]
    assert not _pending()


def _die_before_second_input(monkeypatch):
    """The process dies while the second model input of the run is being saved."""
    manager, store, seen = agent._runs(), agent._runs().store_result, []

    def die(run_id, data, **kwargs):
        if kwargs.get("event_kind") == "model_input":
            seen.append(run_id)
            if seen.count(run_id) == 2:
                raise Crash
        return store(run_id, data, **kwargs)

    monkeypatch.setattr(manager, "store_result", die)
    return manager


def test_resume_after_the_supplement_call_keeps_its_line_without_a_second_one(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 670, awaited=True)
    store = agent._runs().store_result

    def die_at_second_checkpoint(run_id, data, **kwargs):
        if kwargs.get("event_kind") == "run_checkpoint" and json.loads(data)["iteration"] == 2:
            raise Crash  # she read the supplement; its tool batch had just completed
        return store(run_id, data, **kwargs)

    monkeypatch.setattr(agent._runs(), "store_result", die_at_second_checkpoint)
    model = _Model(_opening(671), lambda m: _status("after"), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with pytest.raises(Crash):
        _tick()

    rid, key = model.requests[0]["run_id"], model.late[0][1]["key"]
    assert len(model.requests) == 2
    line = _only(_supplements_in(model.requests[1]["messages"]))
    bound, = _card()["claim"]["supplements"]

    manager = _restart(monkeypatch, rid)
    plan = run_resume.plan_resume(manager, rid)
    assert plan.kind in ("replay_model_tool_response", "continue_checkpoint") and plan.auto_resume
    agent.resume_durable_run(rid)
    _tick()
    assert manager.manifest(rid)["status"] == "done"
    two, three = model.requests[1], model.requests[2]
    _same_prefix(two, three)
    assert _supplements_in(three["messages"]) == [line]
    inputs = _inputs(rid, manager)
    assert [_supplements_in(value["messages"]) for _, value in inputs] == [[], [line], [line]]
    row = _card()
    assert row["claim"] is None and len(_supplement_history(row)) == 1
    finished = _finished_claim(row, rid)
    assert [s["call_id"] for s in finished["supplements"]] == [bound["call_id"]]
    assert [row["results"][k]["shown"]["call_id"] for k in (first_fact["key"], key)] == [
        inputs[0][0]["call_id"], inputs[1][0]["call_id"]]
    assert not _pending()
    _tick()
    assert len(model.requests) == 3


def test_pause_during_the_outage_forbids_the_saved_supplement_on_resume(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 673, awaited=True)
    _die_before_second_input(monkeypatch)
    model = _Model(_opening(674), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with pytest.raises(Crash):
        _tick()
    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    assert len(_card()["claim"]["supplements"]) == 1  # saved before the crash, never sent
    assert _decision("defer")["phase"] == "deferred"  # she pauses the work while the process is down

    manager = _restart(monkeypatch, rid)
    assert run_resume.plan_resume(manager, rid).kind == "continue_checkpoint"
    agent.resume_durable_run(rid)
    _tick()
    # Her pause is honoured: nothing is joined and no request is repeated.
    assert manager.manifest(rid)["status"] == "paused" and len(model.requests) == 1
    row = _card()
    assert row["author_phase"] == "deferred" and row["claim"]["run_id"] == rid
    assert len(row["claim"]["supplements"]) == 1
    assert [_supplements_in(value["messages"]) for _, value in _inputs(rid, manager)] == [[]]

    manager.transition(rid, "cancelled", expected="paused", reason="owner stopped the private run")
    _tick()
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    assert row["results"][first_fact["key"]]["settled"] == rid
    late_item = row["results"][late["key"]]
    assert late_item["shown"] is None and late_item["muted"] and not _pending()
    assert len(_supplement_history(row)) == 1
    _tick()
    assert len(model.requests) == 1
    _decision("resume")
    _tick()
    alone = model.requests[-1]
    assert len(model.requests) == 2 and alone["run_id"] != rid
    assert _supplements_in(alone["messages"]) == [] and late["key"] in json.dumps(alone["messages"])
    assert _card()["results"][late["key"]]["shown"]["run_id"] == alone["run_id"]


def test_card_edited_between_the_boundary_and_admission_refuses_the_call(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 675, awaited=True)
    store, seen = agent._runs().store_result, []

    def edit(run_id, data, **kwargs):
        if kwargs.get("event_kind") == "model_input":
            seen.append(run_id)
            if seen.count(run_id) == 2:
                # Her own file with a valid fingerprint, but another text than the saved line.
                row = _card()
                saved, = row["claim"]["supplements"]
                bundle = json.loads(saved["bundle"])
                bundle["author"]["next_move"] = "a step she never accepted"
                saved["bundle"] = json.dumps(bundle, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":"))
                _write_card(row)
        return store(run_id, data, **kwargs)

    monkeypatch.setattr(agent._runs(), "store_result", edit)
    model = _Model(_opening(676), lambda m: _say("never reached"), lambda m: _say("Checked alone."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    assert len(model.requests) == 1, "a line that differs from its card record reached the provider"
    inputs = _inputs(rid)
    line = _only(_supplements_in(inputs[1][1]["messages"]))
    row = _card()
    edited, = _finished_claim(row, rid)["supplements"]
    assert SUPPLEMENT + edited["bundle"] != line and edited["call_id"] == inputs[1][0]["call_id"]
    assert agent._runs().manifest(rid)["status"] == "failed" and row["claim"] is None
    assert row["results"][late["key"]]["shown"] is None and _pending() == {event["dedup_key"]}
    _tick()
    alone = model.requests[-1]
    assert len(model.requests) == 2 and alone["run_id"] != rid
    assert _supplements_in(alone["messages"]) == [] and not _pending()


def test_a_rival_result_for_the_same_assignment_is_left_to_the_ordinary_pass(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 677, awaited=True)

    def opening(model):
        fact = _arrives(model, 678)
        row = _card()
        rival = copy.deepcopy(row["results"][first_fact["key"]])
        rival.update(fact=dict(fact, key="f" * 64, result_sha="b" * 64),
                     expected=False, muted=True, quiet=True, publications={})
        row["results"]["f" * 64] = rival  # an earlier, unexpected rival for the same assignment
        _write_card(row)
        return _status()

    model = _Model(opening, lambda m: _say("Checked mine."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    # The boundary neither takes the contested result nor holds the card for it.
    assert len(model.requests) == 2 and agent._runs().manifest(rid)["status"] == "done"
    assert all(_supplements_in(r["messages"]) == [] for r in model.requests)
    assert late["key"] not in json.dumps(model.requests[1]["messages"])
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    assert late["key"] not in row["results"] and _pending() == {event["dedup_key"]}
    _tick()  # the ordinary pass alone decides what two results for one assignment mean
    row = _card()
    assert row["reconciliation"]["reason"] == "conflicting outcomes for the same target"
    assert len(model.requests) == 2


@pytest.mark.parametrize("damage", ["keys", "bundle", "root", "event", "wakes", "stray_field",
                                    "not_a_list", "not_a_record"])
def test_damaged_supplement_records_fail_closed(pump, monkeypatch, damage):
    first, first_fact = _publish(ROOT, 679, awaited=True)
    model = _Model(_opening(680), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid = model.requests[0]["run_id"]
    manager = agent._runs()
    row = _card()
    claim = _finished_claim(row, rid)
    good, = claim["supplements"]
    assert work_return._supplements(claim) == [good]
    assert work.claim_keys(claim) == claim["keys"] + good["keys"]
    calls = work_return._calls(manager, rid)
    inputs = [event["call_id"] for event, _ in _inputs(rid, manager)]
    assert [work_return._due(claim, calls, call_id) for call_id in inputs] == [[], [good]]
    assert work_return.presentation_valid(manager, row, good["keys"][0])

    broken = copy.deepcopy(claim)
    record, = broken["supplements"]
    if damage == "keys":
        record["keys"] = record["keys"] + ["0" * 64]
    elif damage == "bundle":
        record["bundle"] = "{"
    elif damage == "root":
        bundle = json.loads(record["bundle"])
        record["bundle"] = json.dumps(dict(bundle, root="code-00000000"), sort_keys=True)
    elif damage == "event":
        record["events"] = []
    elif damage == "wakes":
        record["wakes"] = []
    elif damage == "stray_field":
        record["note"] = "free text"
    elif damage == "not_a_list":
        broken["supplements"] = record
    else:
        broken["supplements"] = ["text"]
    with pytest.raises(work.Conflict):
        work_return._supplements(broken)
    with pytest.raises(work.Conflict):
        work_return._input_exact(work_return._dir_state(manager, rid), broken, calls, inputs[1])
    assert not work_return.presentation_valid(manager, dict(row, claim=broken), good["keys"][0])


def test_resume_of_the_final_text_lands_with_the_supplement_and_settles_both(pump, monkeypatch):
    first, first_fact = _publish(ROOT, 681, awaited=True)
    store, outputs = agent._runs().store_result, []

    def die_after_second_output(run_id, data, **kwargs):
        ref = store(run_id, data, **kwargs)
        if kwargs.get("event_kind") == "model_output":
            outputs.append(run_id)
            if outputs.count(run_id) == 2:
                raise Crash  # she answered the supplement; the run was not landed yet
        return ref

    monkeypatch.setattr(agent._runs(), "store_result", die_after_second_output)
    model = _Model(_opening(682), lambda m: _say("Checked both results."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with pytest.raises(Crash):
        _tick()

    rid, key = model.requests[0]["run_id"], model.late[0][1]["key"]
    assert len(model.requests) == 2
    line = _only(_supplements_in(model.requests[1]["messages"]))
    manager = _restart(monkeypatch, rid)
    assert run_resume.plan_resume(manager, rid).kind == "authored_output"
    agent.resume_durable_run(rid)
    assert manager.manifest(rid)["status"] == "done"
    _tick()  # the ordinary pass settles the finished claim
    inputs = _inputs(rid, manager)
    assert [_supplements_in(value["messages"]) for _, value in inputs] == [[], [line]]
    row = _card()
    assert row["claim"] is None and not row.get("reconciliation")
    proofs = [row["results"][k]["shown"] for k in (first_fact["key"], key)]
    assert [p["call_id"] for p in proofs] == [event["call_id"] for event, _ in inputs]
    assert {p["run_id"] for p in proofs} == {rid} and not _pending()
    _tick()
    assert len(model.requests) == 2, "a presented result opened another run"


@pytest.mark.parametrize("damage", ["journal", "card"])
def test_damage_between_the_boundary_and_admission_never_reaches_the_provider(pump, monkeypatch,
                                                                            damage):
    first, first_fact = _publish(ROOT, 683, awaited=True)
    store, seen = agent._runs().store_result, []
    card, intact = work._location(agent.BASE, ROOT) / "TASK.md", {}

    def tear(run_id, data, **kwargs):
        ref = store(run_id, data, **kwargs)
        if kwargs.get("event_kind") == "model_input":
            seen.append(run_id)
            if seen.count(run_id) == 2:
                if damage == "journal":
                    events = agent._runs()._find(run_id) / "events.jsonl"
                    raw = events.read_bytes()
                    events.write_bytes(raw[:len(raw) - 24])  # a torn tail of the run journal
                else:
                    intact["bytes"] = card.read_bytes()
                    card.write_bytes(b"{")  # the card can no longer be read at all
        return ref

    monkeypatch.setattr(agent._runs(), "store_result", tear)
    model = _Model(_opening(684), lambda m: _say("never reached"), lambda m: _say("Checked alone."))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()

    rid, (event, late) = model.requests[0]["run_id"], model.late[0]
    assert len(model.requests) == 1, "a supplement was sent on damaged evidence"
    assert agent._runs().manifest(rid)["status"] != "done"
    _tick()
    assert len(model.requests) == 1 and event["dedup_key"] in _pending()
    if damage == "card":
        card.write_bytes(intact["bytes"])  # her card is back; nothing was presented meanwhile
        _tick()
        _tick()
        row = _card()
        assert row["claim"] is None and not row.get("reconciliation")
        alone = model.requests[-1]
        assert len(model.requests) == 2 and alone["run_id"] != rid
        assert _supplements_in(alone["messages"]) == [] and not _pending()
        assert row["results"][late["key"]]["shown"]["run_id"] == alone["run_id"]
    else:
        # A torn journal proves nothing: the late result is neither shown nor acknowledged.
        row = _card()
        assert row["results"][late["key"]]["shown"] is None
        assert row["claim"]["run_id"] == rid and row.get("reconciliation")
