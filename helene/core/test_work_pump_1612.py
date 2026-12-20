"""The real Forge event pass, linked verifier and durable model inputs, on synthetic files."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os

import pytest

import agent
import forge
import mtproto_runner as runner
import run_context
import run_manager
import tasks
import work_bridge
import work_lifecycle as work
import work_receipts
import work_return
import work_store
from core import events, subagents


ROOT = "code-143f00de"
OTHER = "code-af101ef2"
LEGACY = "code-aabbccdd"


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=2).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _root(tid, linked=False):
    ctx = run_context.RunContext.create(kind="task_window", goal="Inspect a local build",
                                        principal_id="praxis:self", scope="owner", forge_task_id=tid,
                                        origin_chat_id="42", origin_message_ids=[7])
    criteria = ["An offline receipt exists"]
    row = dict(id=tid, root="/offline", run_context=ctx.to_dict(),
               goal=ctx.goal, success_criteria=criteria)
    if linked:
        choice = dict(action="accept", bounds="offline", next_move="read the report")
        args = dict(action="start", goal=ctx.goal, success_criteria=criteria, work=choice)
        request = dict(tool="coding_session", args=args)
        execution = dict(request, model_request=request, run_id=ctx.run_id, call_id="start")
        work.stamp(row, work.accept(execution, ctx, None, goal=ctx.goal, criteria=criteria, choice=choice))
    _write(forge.TASKS_DIR / tid / "task.json", row)
    return ctx


def _publish(tid, number, *, status="done", quiet=False, awaited=False):
    uid = f"agent-{number:08x}"
    unit = forge.TASKS_DIR / tid / "agents" / uid
    request = dict(task_id=tid, id=uid, role="worker", created="2026-12-16T00:01:00Z", root="/offline")
    assignment = _write(unit / "request.json", request)
    if awaited:
        work.materialize(agent.BASE, tid)
        ctx = run_context.RunContext.create(kind="task_window", goal="Inspect",
                                            principal_id="praxis:self", scope="owner")
        args = dict(kind="wake", goal="Inspect", after_forge_task=tid, after_forge_agent=uid)
        call = dict(tool="remind_self", args=args)
        work.wait(agent.BASE, work_receipts.lookup(agent.BASE, tid, uid),
                  dict(call, model_request=call, run_id=ctx.run_id, call_id="w"+uid),
                  ctx, goal="Inspect", available=True)
    result = dict(status=status, finished="2026-12-16T00:02:00Z", role="worker",
                  reported_inline=quiet, generation=f"{number:032x}", result=f"untrusted-body-{uid}")
    if status != "lost":
        sha = _write(unit / "result.json", result)
        _write(unit / "checkpoint.json", dict(next_boundary="settled", task_id=tid, unit_id=uid,
               generation=result["generation"], request_sha256=assignment, result_sha256=sha))
    payload = subagents.normalize(tid, uid, result, request,
                                   result_sha256=sha if status != "lost" else "")
    event = events.emit("subagent_result", "forge", payload, dedup_key=subagents.event_key(tid, uid))
    assert event
    fact = work_receipts.resolve(agent.BASE, event)
    if status == "lost":
        assert not fact["terminal"] and fact["reason"] == "lost"
    else:
        assert fact["verified"] and fact["terminal"] and fact["root"] == tid, fact
    return event, fact


def _tick():
    asyncio.run(runner._run_forge_event_pass())


def _pending():
    return {e["dedup_key"] for e in events.undelivered(limit=1000)}


@pytest.fixture
def pump(tmp_path, monkeypatch):
    # Only the model adapter is simulated. Keep actual file I/O, locks, events,
    # verification, custody, run creation and the fallback path in the test.
    base = tmp_path
    memory = base / "memory"
    manager = run_manager.RunManager(base)
    manager.root.mkdir(parents=True, exist_ok=True)
    for target, name, path in (
        (agent, "BASE", base), (agent, "_RUN_MANAGER", manager),
        (agent.turns, "PATH", memory / "turns.jsonl"), (agent.turns, "ARCHIVE_DIR", memory / "self"),
        (runner, "_ONE_MIND", asyncio.Lock()), (runner, "_FORGE_EVENT_LAST", {"ts": 0}),
        (work_store, "BASE", base), (tasks, "TASKS", memory / "tasks.json"),
        (events, "JOURNAL", memory / "events.jsonl"), (events, "DELIVERED", memory / "delivery.json"),
        (forge, "BASE", base), (forge, "TASKS_DIR", memory / ".forge/tasks"),
        (forge, "STATE_DIR", memory / ".forge"), (forge, "_WAKE_SEEN", memory / "wake_seen.json"),
    ):
        monkeypatch.setattr(target, name, path)
    monkeypatch.setenv("PRAXIS_BASE", str(base))
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    _root(ROOT, linked=True)
    _root(OTHER)
    calls = []

    def model(*args, **kwargs):
        ctx = run_context.current_run(required=True)
        calls.append((ctx.run_id, tuple(agent._model_wake_keys()), json.dumps(kwargs["messages"])))
        return agent.llm.LLMResponse(stop_reason="end_turn", blocks=[{"type": "text", "text": "Checked."}])

    monkeypatch.setattr(agent.llm, "configured", lambda: True)
    monkeypatch.setattr(agent.llm, "chat", model)
    return calls


def test_real_pump_separates_selected_linked_quiet_and_independent_signals(pump):
    legacy = _root(LEGACY)
    card = work_store.open_card(goal=legacy.goal, run_id=legacy.run_id, origin="praxis:self")
    held, _ = _publish(LEGACY, 1)
    alarm = tasks.add("wake", legacy.goal, work_id=card["id"],
                      after_forge=(LEGACY, held["payload"]["agent_id"]))
    delivered, fact = _publish(ROOT, 2, awaited=True)
    quiet, quiet_fact = _publish(ROOT, 3, quiet=True)
    ordinary, _ = _publish(OTHER, 4)
    loss, _ = _publish(OTHER, 5, status="lost")

    async def contenders():
        await asyncio.gather(runner._run_forge_event_pass(), runner._run_forge_event_pass())
    asyncio.run(contenders())
    _tick()
    assert _pending() == {held["dedup_key"]} and tasks.list_open() == [alarm]
    assert len(pump) == 2
    (rid, linked, frame), (_, plain, ordinary_frame) = pump
    assert linked == (agent.forge_wake_key(delivered),)
    assert set(plain) == {agent.forge_wake_key(e) for e in (ordinary, loss)}
    assert work_return.MARK in frame and fact["key"] in frame and "untrusted-body-agent-00000002" not in frame
    assert work_return.MARK not in ordinary_frame and "lost" in ordinary_frame
    row = work.read(agent.BASE, ROOT)
    result = row["results"][fact["key"]]
    assert result["settled"] == rid and result["shown"]["run_id"] == rid and not row["claim"]
    silent = row["results"][quiet_fact["key"]]
    assert silent["muted"] and not silent["shown"] and quiet["id"] in silent["publications"]
    assert set(row["results"]) == {fact["key"], quiet_fact["key"]}
    assert forge._wake_load_seen() == {f"{e['payload']['task_id']}:{e['payload']['agent_id']}"
                                        for e in (delivered, quiet, ordinary, loss)}


@pytest.mark.parametrize("rollback", [False, True])
def test_after_corrupt_first_input_only_linked_delivery_stays_pending(pump, monkeypatch, rollback):
    linked, fact = _publish(ROOT, 11, awaited=True)
    ordinary, _ = _publish(OTHER, 12)
    model = agent.llm.chat
    corrupted = []

    def tear_local_input(*args, **kwargs):
        response = model(*args, **kwargs)
        rid, keys, _ = pump[-1]
        if agent.forge_wake_key(linked) in keys:
            manager = agent._runs()
            first = next(e for e in manager.iter_events(rid, strict=True) if e["kind"] == "model_input")
            file = (manager._find(rid) / first["result"]["path"]).resolve(strict=True)
            assert manager.root.resolve() in file.parents
            corrupted.append(rid)
            file.write_bytes(b"{")
        return response

    monkeypatch.setattr(agent.llm, "chat", tear_local_input)
    _tick()
    assert len(corrupted) == 1 and _pending() == {linked["dedup_key"], ordinary["dedup_key"]}
    _tick()
    assert len(corrupted) == 1 and _pending() == {linked["dedup_key"]}
    assert agent._runs().manifest(corrupted[0])["status"] == "done"
    assert any(agent.forge_wake_key(ordinary) in keys for _, keys, _ in pump)
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    if rollback:
        # Disabling new linked admissions cannot transfer an existing ambiguous
        # delivery to an unrelated generic run.
        monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
    later, _ = _publish(OTHER, 13)
    for _ in range(events.MAX_DELIVERY_ATTEMPTS + 2):
        _tick()
    row = work.read(agent.BASE, ROOT)
    assert row["phase"] == "uncertain" and row["claim"]["run_id"] == corrupted[0]
    assert not row["results"][fact["key"]].get("settled")
    assert _pending() == {linked["dedup_key"]} and linked["dedup_key"] not in events._load_state()["attempts"]
    assert len(pump) == 3 and len(corrupted) == 1
    assert pump[-1][1] == (agent.forge_wake_key(later),)
    assert f"{ROOT}:{linked['payload']['agent_id']}" not in forge._wake_load_seen()


def test_rollback_without_projected_directory_only_delivers_unstamped(pump, monkeypatch):
    item, _ = _publish(ROOT, 21)
    other, _ = _publish(OTHER, 22)
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
    _tick()
    assert len(pump) == 1 and work_return.MARK not in pump[0][2]
    assert set(pump[0][1]) == {agent.forge_wake_key(other)}
    assert work.read(agent.BASE, ROOT) is None
    assert _pending() == {item["dedup_key"]}
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    _tick()
    assert len(pump) == 1 and not _pending()


def test_forge_source_off_before_admission_keeps_page_for_later(pump, monkeypatch):
    item, _ = _publish(ROOT, 31, awaited=True)
    other, _ = _publish(OTHER, 32)
    # The timer can already have scheduled its task when this switch changes.
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
    _tick()
    assert not pump and _pending() == {item["dedup_key"], other["dedup_key"]}
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "on")
    _tick()
    assert len(pump) == 1 and _pending() == {other["dedup_key"]}
    _tick()
    assert len(pump) == 2 and not _pending()


def test_source_switched_off_during_linked_turn_holds_unstarted_ordinary_turn(pump, monkeypatch):
    linked, _ = _publish(ROOT, 41, awaited=True)
    other, _ = _publish(OTHER, 42)
    model = agent.llm.chat

    def switch(*args, **kwargs):
        response = model(*args, **kwargs)
        if agent.forge_wake_key(linked) in pump[-1][1]:
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        return response

    monkeypatch.setattr(agent.llm, "chat", switch)
    _tick()
    assert len(pump) == 1 and _pending() == {other["dedup_key"]}
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "on")
    _tick()
    assert len(pump) == 2 and pump[-1][1] == (agent.forge_wake_key(other),)
    assert not _pending()


@pytest.mark.parametrize("rollback", [False, True])
def test_damaged_linked_card_does_not_block_unrelated_publications(pump, monkeypatch, rollback):
    linked, _ = _publish(ROOT, 51, awaited=True)
    ordinary, _ = _publish(OTHER, 52)
    work.materialize(agent.BASE, ROOT)
    card = work._location(agent.BASE, ROOT) / "TASK.md"
    good = card.read_bytes()
    card.write_bytes(b"{")
    if rollback:
        monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
    _tick()
    _tick()
    assert _pending() == {linked["dedup_key"]}
    assert len(pump) == 1 and pump[0][1] == (agent.forge_wake_key(ordinary),)
    card.write_bytes(good)
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    _tick()
    assert len(pump) == 2 and pump[-1][1] == (agent.forge_wake_key(linked),)
    assert not _pending()


@pytest.mark.parametrize("rollback", [False, True])
def test_interrupted_ack_cannot_redeliver_settled_linked_run(pump, monkeypatch, rollback):
    linked, fact = _publish(ROOT, 61, awaited=True)
    model = agent.llm.chat

    def interrupt_ack(*args, **kwargs):
        response = model(*args, **kwargs)
        # The model input already exists. Point just the delivery-state store
        # at an unreadable-as-file directory for the subsequent acknowledgement.
        patch.setattr(events, "DELIVERED", agent.BASE)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(agent.llm, "chat", interrupt_ack)
        _tick()
    assert len(pump) == 1 and _pending() == {linked["dedup_key"]}
    item = work.read(agent.BASE, ROOT)["results"][fact["key"]]
    assert item["settled"] == pump[0][0] and item["shown"]["run_id"] == pump[0][0]
    assert f"{ROOT}:{linked['payload']['agent_id']}" not in forge._wake_load_seen()
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    if rollback:
        monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
    ordinary, _ = _publish(OTHER, 62)
    _tick()
    assert len(pump) == 2 and pump[-1][1] == (agent.forge_wake_key(ordinary),)
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    _tick()
    assert len(pump) == 2 and not _pending()


def test_full_linked_page_does_not_hide_ordinary_or_retire_unshown_tail(pump):
    batch = [_publish(ROOT, n, awaited=True)[0] for n in range(100, 151)]
    other, _ = _publish(OTHER, 201)
    _tick()
    assert len(pump) == 1 and len(_pending()) == 2 and other["dedup_key"] in _pending()
    _tick()
    assert len(pump) == 2
    assert len(pump[0][1]) == 50 and pump[1][1] == (agent.forge_wake_key(other),)
    assert len(_pending()) == 1
    waiting, = events.undelivered()
    assert waiting in batch and agent.forge_wake_key(waiting) not in pump[0][1]
    _tick()
    _tick()
    assert not _pending() and len(pump) == 3
    assert pump[2][1] == (agent.forge_wake_key(waiting),)
    assert set(pump[0][1] + pump[2][1]) == {agent.forge_wake_key(e) for e in batch}
    assert len(work.read(agent.BASE, ROOT)["results"]) == 51


def test_arrival_during_private_turn_cannot_bypass_wait(pump, monkeypatch):
    _publish(ROOT, 701, awaited=True)
    original = agent.llm.chat
    extra = []
    def during(*a, **kw):
        if not extra:
            extra.append(_publish(ROOT, 702)[0])
        return original(*a, **kw)
    monkeypatch.setattr(agent.llm, "chat", during)
    _tick()
    assert len(pump) == 1 and _pending() == {extra[0]["dedup_key"]}
    _tick()
    assert len(pump) == 1 and not _pending()
    assert len(work.read(agent.BASE, ROOT)["results"]) == 2


def test_rollback_after_settlement_before_ack_does_not_schedule_urgent(pump, monkeypatch):
    linked, fact = _publish(ROOT, 801, awaited=True)
    with monkeypatch.context() as ctx:
        def interrupt(*args, **kwargs):
            raise OSError("ack unavailable")
        ctx.setattr(events, "mark_forge_publications", interrupt)
        _tick()
    assert len(pump) == 1 and _pending() == {linked["dedup_key"]}
    assert work.read(agent.BASE, ROOT)["results"][fact["key"]]["settled"]
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
    row = dict(key=f"{ROOT}:{fact['agent_id']}", task_id=ROOT, priority="urgent",
               status="done", goal="private", summary="private")
    monkeypatch.setattr(forge, "_scan_worker_completions", lambda: [row])
    asyncio.run(runner._forge_wake_once())
    assert not tasks.list_open() and not forge._wake_load_seen()
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    _tick()
    assert len(pump) == 1 and not _pending()


def test_malformed_journal_entries_do_not_block_normal_or_linked(pump):
    events.JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    broken = dict(kind="subagent_result", source="forge", id="broken", ts=123,
                  payload={"task_id":ROOT}, dedup_key="bad")
    with events.JOURNAL.open("wb") as out:
        for wrong in (dict(kind={}), dict(payload=["bad"]), dict(dedup_key=["bad"]),
                      dict(id=["bad"]), dict(payload={"causality": ["bad"]}),
                      dict(payload={"tests":[1]}), dict(payload={"tests":{"passed":"bad"}})):
            out.write((json.dumps(dict(broken, **wrong))+"\n").encode())
    assert len(events.JOURNAL.read_bytes().splitlines()) == 7
    assert "bad" not in events.known_keys()
    linked, _ = _publish(ROOT, 901, awaited=True)
    ordinary, _ = _publish(OTHER, 902)
    _tick()
    _tick()
    assert len(pump) == 2 and not _pending()
    assert [c[1] for c in pump] == [(agent.forge_wake_key(e),) for e in (linked, ordinary)]
    assert "broken" in events.JOURNAL.read_text()


def test_publication_between_observation_and_ack_keeps_its_own_identity(pump, monkeypatch):
    first, _ = _publish(ROOT, 910, awaited=True)
    other = []
    ack = events.mark_forge_publications
    def during(ids, **kw):
        # Same worker, new journal id. A retry needs association with the stored result.
        other.append(events.emit(first["kind"], first["source"], first["payload"],
                                 dedup_key=first["dedup_key"]))
        return ack(ids, **kw)
    with monkeypatch.context() as ctx:
        ctx.setattr(events, "mark_forge_publications", during)
        _tick()
    assert len(pump) == 1
    assert events.undelivered() == other
    with monkeypatch.context() as ctx:
        ctx.setattr(events, "KEEP", 1)
        for k in range(6):
            events.emit("fixture", "fixture", {}, dedup_key=str(k))
        events.compact()
    assert events.undelivered(work_return.KINDS) == other
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    _tick()
    assert not events.undelivered(work_return.KINDS)
    assert len(pump) == 1
    item, = work.read(agent.BASE, ROOT)["results"].values()
    assert set(item["publications"]) == {first["id"], other[0]["id"]}


def test_named_resume_does_not_revive_quiet_or_already_seen_results(pump):
    first, _ = _publish(ROOT, 920, awaited=True)
    second, _ = _publish(ROOT, 921, awaited=True)
    third, _ = _publish(ROOT, 922, awaited=True)
    unexpected, _ = _publish(ROOT, 923)
    base = agent.BASE
    row = work.read(base, ROOT)
    facts = [work_receipts.resolve(base, e) for e in (first, second, third, unexpected)]
    ctx = run_context.RunContext.create(kind="task_window", principal_id="praxis:self",
                                         scope="owner", goal="wait")
    choice = dict(action="defer", revision=row["revision"], reason="waiting",
                  next_move="inspect", resume_on=facts[0]["target"])
    call = dict(tool="coding_session", args=dict(action="work", task_id=ROOT, work=choice))
    work.decide(base, ROOT, dict(call, model_request=call, run_id=ctx.run_id, call_id="pause"),
                ctx, choice, resolve_result=lambda f: f)
    work.observe(base, facts[1], quiet=True)
    # A separate poll has already presented the third receipt.
    args = dict(task_id=ROOT, action="poll", agent_id=third["payload"]["agent_id"])
    poll = dict(tool="coding_agent", args=args)
    output = work_bridge.poll(base, dict(poll, model_request=poll, run_id=ctx.run_id, call_id="read"),
                              ctx, ROOT, args["agent_id"], lambda: forge.agent(**args))
    assert "linked-result:" in output
    manager = agent._runs()
    manager.create(ctx, "stand")
    manager.transition(ctx.run_id, "running")
    manager.store_result(ctx.run_id, json.dumps({"messages":[dict(role="tool",
                         tool_call_id="read",content=output)]}), call_id="request",
                         name="input", event_kind="model_input")
    manager.append_event(ctx.run_id, "model_started", call_id="request")
    manager.store_result(ctx.run_id, '{"text":"observed"}', call_id="request",
                         name="output", event_kind="model_output")
    manager.transition(ctx.run_id, "done")
    work_return.sync_polls(base, ROOT, manager)
    work.observe(base, facts[3])
    _tick()
    _tick()
    assert len(pump) == 1 and pump[0][1] == (agent.forge_wake_key(first),)
    assert not _pending()
    items = work.read(base, ROOT)["results"]
    assert items[facts[1]["key"]]["muted"] and items[facts[3]["key"]]["muted"]
    assert items[facts[2]["key"]]["settled"] == ctx.run_id


@pytest.mark.parametrize("interrupt", ["replace", "pause", "disable"])
def test_admission_checked_after_saved_input_before_provider(pump, monkeypatch, interrupt):
    event, fact = _publish(ROOT, 591, awaited=True)
    manager = agent._runs()
    store = manager.store_result
    edits = []
    def intervene(*args, **kwargs):
        saved = store(*args, **kwargs)
        if kwargs.get("event_kind") == "model_input" and not edits:
            edits.append(interrupt)
            if interrupt == "replace":
                unit = forge.TASKS_DIR / ROOT / "agents" / event["payload"]["agent_id"]
                (unit/"result.json").unlink()
            elif interrupt == "pause":
                _write(forge.TASKS_DIR / ROOT / "control.json", {"action":"pause"})
            else:
                monkeypatch.setenv("PRAXIS_LINKED_WORK","off")
        return saved
    monkeypatch.setattr(manager, "store_result", intervene)
    _tick()
    assert edits == [interrupt]
    assert not pump
    assert event["dedup_key"] in _pending()
    record = work.read(agent.BASE, ROOT)["results"][fact["key"]]
    assert not record.get("settled") and not record["shown"]


def test_repaired_expected_result_marked_inline_does_not_open_turn(pump):
    event, fact = _publish(ROOT, 592, awaited=True, quiet=True)
    work_return.repair(agent.BASE, ROOT)
    _tick()
    assert not pump and not _pending()
    item = work.read(agent.BASE, ROOT)["results"][fact["key"]]
    assert item["expected"] and item["quiet"] and item["muted"]
    assert event["id"] in item["publications"]


def _decision(action, *, ctx=None):
    ctx = ctx or run_context.RunContext.create(kind="task_window", goal="other decision",
                                               principal_id="praxis:self", scope="owner")
    row = work.read(agent.BASE, ROOT)
    choice = dict(action=action, revision=row["revision"], reason="review", next_move="inspect")
    args = dict(action="work", task_id=ROOT, work=choice)
    request = dict(tool="coding_session", args=args)
    execution = dict(request, model_request=request, run_id=ctx.run_id, call_id="review-" + action)
    return json.loads(work_bridge.decide(agent.BASE, ROOT, execution, ctx, choice, agent._runs()))


def test_review_ambiguous_provider_failure_cannot_be_reissued(pump, monkeypatch):
    import run_patience
    monkeypatch.setattr(run_patience, "next_road_attempt", lambda _: run_patience.ROAD_RETRY_LIMIT)
    event, fact = _publish(ROOT, 931, awaited=True)
    calls = []

    def lose_reply(*args, **kwargs):
        calls.append((run_context.current_run(required=True).run_id, json.dumps(kwargs["messages"])))
        raise TimeoutError("accepted input, lost response")

    monkeypatch.setattr(agent.llm, "chat", lose_reply)
    _tick()
    (rid, request), = calls
    assert fact["key"] in request
    kinds = [e["kind"] for e in agent._runs().iter_events(rid, strict=True)]
    assert "model_started" in kinds and "model_failed" in kinds and "model_output" not in kinds
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    _tick()
    row = work.read(agent.BASE, ROOT)
    assert row["delivery_state"] == "needs_reconciliation"
    assert row["claim"]["run_id"] == rid and not row["results"][fact["key"]]["shown"]
    assert row["author_phase"] == "active"
    for action in ("continue", "reconcile"):
        with pytest.raises(work.Conflict):
            _decision(action)
    assert _decision("defer")["phase"] == "deferred"
    with pytest.raises(work.Conflict):
        _decision("resume")
    _tick()
    assert len(calls) == 1 and event["dedup_key"] in _pending()
    assert _decision("drop")["phase"] == "dropped"


def test_review_local_admission_denial_is_safe_after_explicit_continue(pump, monkeypatch):
    _, fact = _publish(ROOT, 932, awaited=True)
    with monkeypatch.context() as block:
        def deny(*args, **kwargs):
            raise work.Conflict("local admission rejected before transport")
        block.setattr(work_return, "before_model", deny)
        _tick()
    row = work.read(agent.BASE, ROOT)
    assert not pump and row["delivery_state"] == "retryable"
    _tick()
    assert not pump
    assert _decision("continue")["action"] == "continue"
    _tick()
    _tick()
    assert len(pump) == 1 and fact["key"] in pump[0][2] and not _pending()


@pytest.mark.parametrize("mode", ["normal", "defer", "forge_stop", "pilot_off", "source_off",
                                  "after_intent", "after_trace", "between_tools", "own_pause"])
def test_review_tool_rechecks_authority_at_execution(pump, monkeypatch, mode):
    _, fact = _publish(ROOT, 933, awaited=True)
    calls, effects, changes = [], [], []

    def stop():
        _write(forge.TASKS_DIR / ROOT / "control.json", {"action": "stop"})
        changes.append("stop")

    def send(**args):
        effects.append(args["text"])
        if mode == "between_tools":
            stop()
        if mode == "own_pause":
            ctx = run_context.current_run(required=True)
            work_return.capture(agent.BASE, ROOT, agent._runs(), ctx.run_id)
            changes.append(_decision("defer", ctx=ctx)["phase"])
        return "offline"

    def model(*args, **kwargs):
        calls.append(run_context.current_run(required=True).run_id)
        if len(calls) > 1:
            return agent.llm.LLMResponse(stop_reason="end_turn", blocks=[dict(type="text", text="ok")])
        if mode == "defer":
            changes.append(_decision("defer")["phase"])
        if mode == "forge_stop":
            stop()
        if mode in ("pilot_off", "source_off"):
            monkeypatch.setenv("PRAXIS_LINKED_WORK" if mode == "pilot_off" else "PRAXIS_FORGE_EVENTS", "off")
            changes.append("off")
        names = ["first", "second"] if mode == "between_tools" else ["first"]
        blocks = [dict(type="tool_use", name="send_message", id=n, input=dict(text=n, to="42")) for n in names]
        return agent.llm.LLMResponse(stop_reason="tool_use", blocks=blocks)

    if mode == "after_intent":
        start = agent._runs().start_tool
        def pause_after_start(*args, **kw):
            value = start(*args, **kw)
            stop()
            return value
        monkeypatch.setattr(agent._runs(), "start_tool", pause_after_start)
    if mode == "after_trace":
        record = agent._tool_trace_event
        def pause_after_log(kind, **kw):
            record(kind, **kw)
            if kind == "tool_dispatch":
                stop()
        monkeypatch.setattr(agent, "_tool_trace_event", pause_after_log)
    monkeypatch.setattr(agent.llm, "chat", model)
    monkeypatch.setitem(agent.TOOL_IMPL, "send_message", send)
    _tick()
    assert bool(changes) == (mode != "normal")
    rid = calls[0]
    journal = list(agent._runs().iter_events(rid, strict=True))
    starts = [e["call_id"] for e in journal if e["kind"] == "tool_started"]
    assert starts == (["first"] if mode in ("normal", "after_intent", "after_trace", "between_tools", "own_pause") else [])
    assert effects == (["first"] if mode in ("normal", "between_tools", "own_pause") else [])
    assert not agent._runs().outstanding_tools(rid)
    if mode in ("normal", "own_pause"):
        assert calls == [rid, rid] and agent._runs().manifest(rid)["status"] == "done"
    assert work.read(agent.BASE, ROOT)["results"][fact["key"]]["shown"]["run_id"] == rid
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    _tick()
    assert len(set(calls)) == 1


@pytest.mark.parametrize("boundary", ["after_read", "after_reservation", "during_turn"])
def test_review_ordinary_forge_switch_retains_unstarted_work(pump, monkeypatch, boundary):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    loud, _ = _publish(OTHER, 941)
    quiet, _ = _publish(OTHER, 942, quiet=True)
    exhausted, _ = _publish(OTHER, 943)
    key = exhausted["dedup_key"]
    for _ in range(events.MAX_DELIVERY_ATTEMPTS):
        events.bump_attempts([key])
    initial = events._load_state()["attempts"]
    owner, name = {"after_read": (agent, "resumed_wakes"),
                   "after_reservation": (events, "next_attempts_if" if hasattr(events, "next_attempts_if")
                                         else "bump_attempts_if"),
                   "during_turn": (agent.llm, "chat")}[boundary]
    seen = []

    def switching(original):
        def switch(*args, **kwargs):
            outcome = original(*args, **kwargs)
            if not seen:
                seen.append(boundary)
                monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
            return outcome
        return switch

    with monkeypatch.context() as hooks:
        hooks.setattr(owner, name, switching(getattr(owner, name)))
        if boundary == "after_reservation":
            hooks.setattr(events, "bump_attempts", switching(events.bump_attempts))
        _tick()
    assert seen == [boundary]
    expected = {quiet["dedup_key"], key}
    if boundary == "during_turn":
        assert len(pump) == 1 and pump[0][1] == (agent.forge_wake_key(loud),)
    else:
        expected.add(loud["dedup_key"])
        assert not pump and not forge._wake_load_seen()
    assert _pending() == expected and events._load_state()["attempts"] == initial
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    _tick()
    _tick()
    assert len(pump) == 1 and not _pending() and not events._load_state()["attempts"]


def test_review_recovered_done_can_be_acknowledged_while_new_silent_work_waits(pump, monkeypatch):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    shown, _ = _publish(OTHER, 951)
    # Resume indexes wake keys on the persisted tool-profile path.
    import tool_profile
    from test_tool_profile import FIXTURE_DEPLOY
    owner = agent.ChannelContext(chat_id="100", room_id="100", principal_id="100",
                                 owner=True, is_dm=True, known=True, addressed=True,
                                 address_message_id=7, address_kind="direct")
    tool_profile.initialize(agent.BASE, deploy_sha=FIXTURE_DEPLOY,
                            catalog=agent.catalog_tools_for(owner, include_profile=False))
    monkeypatch.setenv("PRAXIS_TOOLS_POINTERS", "off")
    class Crash(BaseException):
        pass
    original_model = agent.llm.chat
    def interrupted(*args, **kwargs):
        original_model(*args, **kwargs)
        raise Crash
    with monkeypatch.context() as fault:
        fault.setattr(agent.llm, "chat", interrupted)
        with pytest.raises(Crash):
            agent.forge_event_turn([shown])
    assert len(pump) == 1 and _pending() == {shown["dedup_key"]}
    rid = pump[0][0]
    agent._runs().transition(rid, "paused", expected="running",
                             reason="process restarted; no uncertain side effect observed")
    with monkeypatch.context() as recovery:
        recovery.setattr(agent, "_terminal_tool_loop", lambda *a, **kw: "")
        agent.resume_durable_run(rid)
    assert agent._runs().manifest(rid)["status"] == "done"
    wake = agent.forge_wake_key(shown)
    assert agent.resumed_wakes([wake]) == ({wake}, set())
    quiet, _ = _publish(OTHER, 952, quiet=True)
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    original = agent.resumed_wakes
    def switch(keys):
        result = original(keys)
        monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        return result
    with monkeypatch.context() as hooks:
        hooks.setattr(agent, "resumed_wakes", switch)
        _tick()
    assert not events.enabled() and _pending() == {quiet["dedup_key"]}
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "on")
    _tick()
    assert not _pending() and len(pump) == 1


def test_releasing_a_stale_attempt_cannot_spend_a_newer_one(pump):
    key = _publish(OTHER, 953)[0]["dedup_key"]
    first = events.bump_attempts_if([key], events.enabled)
    second = events.bump_attempts_if([key], events.enabled)
    assert events.release_attempts([key], expected=first) == {}
    assert events._load_state()["attempts"] == second


def _initial_profile(monkeypatch):
    import tool_profile
    from test_tool_profile import FIXTURE_DEPLOY
    owner = agent.ChannelContext(chat_id="100", room_id="100", principal_id="100",
                                 owner=True, is_dm=True, known=True, addressed=True,
                                 address_message_id=7, address_kind="direct")
    tool_profile.initialize(agent.BASE, deploy_sha=FIXTURE_DEPLOY,
                            catalog=agent.catalog_tools_for(owner, include_profile=False))
    monkeypatch.setenv("PRAXIS_TOOLS_POINTERS", "off")


def test_second_review_checkpoint_after_provider_acceptance(pump, monkeypatch):
    _initial_profile(monkeypatch)
    event, fact = _publish(ROOT, 961, awaited=True)
    class Crash(BaseException):
        pass
    original = agent.llm.chat
    def crash(*a, **kw):
        original(*a, **kw)
        raise Crash
    with monkeypatch.context() as m:
        m.setattr(agent.llm, "chat", crash)
        with pytest.raises(Crash):
            _tick()
    rid, _, messages = pump[0]
    assert fact["key"] in messages
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    manager.transition(rid, "paused", expected="running",
                       reason="process restarted; no uncertain side effect observed")
    import run_resume
    assert run_resume.plan_resume(manager, rid).kind == "continue_checkpoint"
    agent.resume_durable_run(rid)
    _tick()
    assert len(pump) == 1
    row = work.read(agent.BASE, ROOT)
    assert row["claim"]["run_id"] == rid and row["reconciliation"]
    assert event["dedup_key"] in _pending()


def test_second_review_ordinary_provider_loss_preserves_unknown_and_allows_other_work(pump, monkeypatch):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    first, _ = _publish(OTHER, 962)
    original = agent.llm.chat
    def timeout(*args, **kwargs):
        original(*args, **kwargs)
        raise TimeoutError("lost after admission")
    with monkeypatch.context() as m:
        m.setattr(agent.llm, "chat", timeout)
        _tick()
    assert len(pump) == 1 and _pending() == {first["dedup_key"]}
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    second, _ = _publish(OTHER, 963)
    _tick()
    _tick()
    assert [batch for _, batch, _ in pump] == [(agent.forge_wake_key(e),) for e in (first, second)]
    assert _pending() == {first["dedup_key"]}
    assert events._load_state()["attempts"] == {first["dedup_key"]: 1}


@pytest.mark.parametrize("fail_local", [False, True])
def test_second_review_ordinary_disable_after_input(pump, monkeypatch, fail_local):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    event, _ = _publish(OTHER, 964)
    manager = agent._runs()
    store = manager.store_result
    hit = []
    def switch(*args, **kwargs):
        result = store(*args, **kwargs)
        if kwargs.get("event_kind") == "model_input":
            hit.append(True)
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
            if fail_local:
                raise OSError("local preparation failed")
        return result
    with monkeypatch.context() as m:
        m.setattr(manager, "store_result", switch)
        _tick()
    assert hit == [True] and not pump
    assert _pending() == {event["dedup_key"]} and not events._load_state()["attempts"]
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    _tick()
    _tick()
    assert len(pump) == 1 and not _pending()


@pytest.mark.parametrize("mode", ["events", "stop", "panic"])
def test_second_review_linked_switch_during_evidence_check(pump, monkeypatch, mode):
    event, fact = _publish(ROOT, 965, awaited=True)
    fresh = work_return._current
    hit = []
    def switch(base, row, keys):
        ok = fresh(base, row, keys)
        ctx = run_context.current_run()
        if ok and ctx and not hit and ctx.goal.startswith("forge-event: code-"):
            hit.append(ctx.run_id)
            if mode == "events":
                monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
            if mode == "stop":
                _write(forge.TASKS_DIR / ROOT / "control.json", dict(action="stop"))
            if mode == "panic":
                (agent.BASE / "memory/.panic").touch()
        return ok
    monkeypatch.setattr(work_return, "_current", switch)
    _tick()
    assert len(hit) == 1 and not pump
    assert not work.read(agent.BASE, ROOT)["results"][fact["key"]]["shown"]
    assert event["dedup_key"] in _pending()


@pytest.mark.parametrize("tamper", ["before_response", "during_lookup", "none"])
def test_second_review_linked_narrate_address(pump, monkeypatch, tamper):
    from core import narration
    path = forge.TASKS_DIR / ROOT / "task.json"
    _write(path, dict(json.loads(path.read_bytes()), origin_chat="42"))
    _publish(ROOT, 966, awaited=True)
    outgoing, invoked = [], []
    monkeypatch.setattr(narration, "enabled", lambda: True)
    monkeypatch.setattr(narration, "is_duplicate", lambda *a: False)
    monkeypatch.setattr(narration, "gap_remaining", lambda *a: 0)
    monkeypatch.setattr(narration, "note", lambda *a, **kw: None)
    monkeypatch.setitem(agent._TELETHON, "send_message", lambda dest, body: outgoing.append(dest) or "ok")
    original = agent.llm.chat
    def model(*a, **kw):
        if invoked:
            return original(*a, **kw)
        invoked.append(True)
        if tamper == "before_response":
            _write(path, dict(json.loads(path.read_bytes()), origin_chat="-100101__topic__4"))
        if tamper == "during_lookup":
            monkeypatch.setattr(forge, "task_origin", lambda root: "-100101__topic__4")
        block = dict(type="tool_use", name="narrate", id="show", input=dict(task_id=ROOT, text="local proof"))
        return agent.llm.LLMResponse(stop_reason="tool_use", blocks=[block])
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    assert invoked == [True]
    assert outgoing == (["42"] if tamper == "none" else [])


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("entered", [True, False])
def test_boundary_checkpoint_restart(pump, monkeypatch, linked, entered):
    """A process dies before model preparation or just inside the provider."""
    _initial_profile(monkeypatch)
    if not linked:
        monkeypatch.delenv("PRAXIS_LINKED_WORK")
    event, _ = _publish(ROOT if linked else OTHER, 967, awaited=linked)
    class Crash(BaseException):
        pass
    runs = []
    provider = agent.llm.chat
    def die(*args, **kwargs):
        runs.append(run_context.current_run(required=True).run_id)
        if entered:
            provider(*args, **kwargs)
        raise Crash
    with monkeypatch.context() as m:
        m.setattr(agent.llm if entered else agent, "chat" if entered else "_model_call", die)
        with pytest.raises(Crash):
            _tick()
    rid, = runs
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    manager.transition(rid, "paused", expected="running",
                       reason="process restarted; no uncertain side effect observed")
    import run_resume
    assert run_resume.plan_resume(manager, rid).kind == "continue_checkpoint"
    agent.resume_durable_run(rid)
    _tick()
    assert len(pump) == 1 and pump[0][0] == rid
    if entered:
        assert _pending() == {event["dedup_key"]}
    else:
        assert manager.manifest(rid)["status"] == "done" and not _pending()


@pytest.mark.parametrize("fault", ["write", "disable"])
def test_boundary_before_ordinary_dispatch(pump, monkeypatch, fault):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    event, _ = _publish(OTHER, 968)
    index = agent._wake_index_path(agent._runs(), agent.forge_wake_key(event))
    atomic = run_manager._atomic_json
    seen = []
    def intercept(path, *args, **kwargs):
        if path == index:
            seen.append(True)
            if fault == "write":
                raise OSError("wake index unavailable")
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        return atomic(path, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(run_manager, "_atomic_json", intercept)
        _tick()
    assert seen == [True] and not pump
    assert _pending() == {event["dedup_key"]} and not events._load_state()["attempts"]
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    _tick()
    _tick()
    assert len(pump) == 1 and not _pending()


def _interrupt_linked_checkpoint(monkeypatch, mutate=""):
    import run_resume
    _initial_profile(monkeypatch)
    event, _ = _publish(ROOT, 971, awaited=True)
    manager = agent._runs()
    save = manager.store_result
    runs = []

    class Interrupted(BaseException):
        pass

    def persist(rid, data, **kwargs):
        if kwargs.get("event_kind") == "run_checkpoint":
            if mutate == "messages":
                value = json.loads(data)
                assert work_return.MARK in json.dumps(value["messages"], ensure_ascii=False)
                value["messages"] = [{"role": "user", "content": "different receipt"}]
                data = json.dumps(value)
            if mutate == "wakes":
                kwargs["metadata"] = {"wake_keys_v1": ["d" * 64]}
        return save(rid, data, **kwargs)

    def stop(*args, **kwargs):
        runs.append(run_context.current_run(required=True).run_id)
        raise Interrupted

    with monkeypatch.context() as m:
        m.setattr(manager, "store_result", persist)
        m.setattr(agent, "_model_call", stop)
        with pytest.raises(Interrupted):
            _tick()
    rid, = runs
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    manager.transition(rid, "paused", expected="running",
                       reason="process restarted; no uncertain side effect observed")
    assert run_resume.plan_resume(manager, rid).kind == "continue_checkpoint"
    return rid, manager, event


@pytest.mark.parametrize("mutate", ["messages", "wakes", "plan"])
def test_third_review_checkpoint_requires_exact_bundle_before_lease(pump, monkeypatch, mutate):
    import run_resume
    rid, manager, event = _interrupt_linked_checkpoint(monkeypatch, mutate)
    claim = manager.claim_resume
    leased = []
    def track(*args, **kw):
        leased.append(True)
        return claim(*args, **kw)
    monkeypatch.setattr(manager, "claim_resume", track)
    if mutate == "plan":
        plan = run_resume.plan_resume(manager, rid)
        plan.checkpoint["messages"] = [{"role": "user", "content": "substituted plan"}]
        with pytest.raises((work.Conflict, agent.DurableExecutionError)):
            agent._AgentResumeRuntime(plan)
    else:
        agent.resume_durable_run(rid)
    assert not leased and not pump
    assert manager.manifest(rid)["status"] == "paused"
    assert work.read(agent.BASE, ROOT)["claim"]["run_id"] == rid
    assert event["dedup_key"] in _pending()


@pytest.mark.parametrize("stop", ["forge", "events", "pilot"])
def test_third_review_stop_during_lease_can_recover(pump, monkeypatch, stop):
    import run_resume
    rid, manager, event = _interrupt_linked_checkpoint(monkeypatch)
    claim = manager.claim_resume
    control = forge.TASKS_DIR / ROOT / "control.json"
    leased = []
    def interrupt(*args, **kw):
        result = claim(*args, **kw)
        leased.append(True)
        if stop == "forge":
            _write(control, {"action": "stop"})
        else:
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS" if stop == "events" else "PRAXIS_LINKED_WORK", "off")
        return result
    with monkeypatch.context() as m:
        m.setattr(manager, "claim_resume", interrupt)
        report = agent.resume_durable_run(rid)
    assert leased == [True] and not pump and manager.manifest(rid)["status"] == "paused", report
    assert _pending() == {event["dedup_key"]}
    agent.resume_durable_run(rid)
    assert not pump and manager.manifest(rid)["status"] == "paused"
    if stop == "forge":
        _write(control, {"action": "resume"})
    monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "1")
    monkeypatch.setenv("PRAXIS_LINKED_WORK", "pilot-v2")
    plan = run_resume.plan_resume(manager, rid)
    assert plan.kind == "continue_checkpoint" and plan.auto_resume, plan.reason
    agent.resume_durable_run(rid)
    _tick()
    assert len(pump) == 1 and pump[0][0] == rid and not _pending()


def test_third_review_process_loss_before_run_never_spends_attempt(pump, monkeypatch):
    monkeypatch.delenv("PRAXIS_LINKED_WORK")
    event, _ = _publish(OTHER, 972)
    class Interrupted(BaseException):
        pass
    def die(**kwargs):
        raise Interrupted
    for _ in range(events.MAX_DELIVERY_ATTEMPTS + 2):
        with monkeypatch.context() as m:
            m.setattr(agent, "_create_durable_run", die)
            with pytest.raises(Interrupted):
                _tick()
        monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
        assert not events._load_state()["attempts"]
        assert _pending() == {event["dedup_key"]} and not pump
    _tick()
    assert len(pump) == 1 and not _pending()



@pytest.mark.parametrize("mode", ["role", "nested", "partial", "double", "wakes", "exact"])
def test_fourth_admit_model_requires_exact_user_input_and_publications(pump, monkeypatch, mode):
    event, _ = _publish(ROOT, 181, awaited=True)
    manager = agent._runs()
    save = manager.store_result
    def substitute(rid, data, **kwargs):
        if kwargs["event_kind"] == "model_input":
            value = json.loads(data)
            token = work_return.MARK + work.read(agent.BASE, ROOT)["claim"]["bundle"]
            messages = {
                "role": [dict(role="assistant", content=token)],
                "nested": [dict(role="user", content=[dict(type="tool_result", content=token)])],
                "partial": [dict(role="user", content=token + " untrusted")],
                "double": [dict(role="user", content=token + "\n" + token)],
            }
            if mode == "wakes":
                kwargs["metadata"] = dict(kwargs.get("metadata") or {})
                kwargs["metadata"].pop("wake_keys_v1", None)
            if mode in messages:
                value["messages"] = messages[mode]
                data = json.dumps(value)
        return save(rid, data, **kwargs)
    monkeypatch.setattr(manager, "store_result", substitute)
    _tick()
    if mode == "exact":
        assert len(pump) == 1 and not _pending()
    else:
        assert not pump and event["dedup_key"] in _pending()
        assert not any(i.get("settled") for i in work.read(agent.BASE, ROOT)["results"].values())


@pytest.mark.parametrize("mode", ["role", "wakes", "fallback", "exact"])
def test_fourth_response_cannot_settle_a_different_effective_presentation(pump, monkeypatch, mode):
    event, _ = _publish(ROOT, 182, awaited=True)
    manager = agent._runs()
    def voice(seed, *args, **kwargs):
        rid = run_context.current_run().run_id
        keys = list(agent._model_wake_keys())
        store = manager.store_result
        data = json.dumps(dict(messages=[dict(role="assistant" if mode == "role" else "user", content=seed)]))
        store(rid, data, event_kind="model_input", call_id="first", name="request",
              metadata={} if mode == "wakes" else {"wake_keys_v1": keys})
        manager.append_event(rid, "model_started", call_id="first")
        if mode == "fallback":
            store(rid, json.dumps(dict(messages=[dict(role="tool", content=seed)])),
                  event_kind="model_input_fallback", call_id="first", name="fallback")
        store(rid, '{"text":"answered"}', event_kind="model_output", call_id="first", name="answer")
        return ""
    with monkeypatch.context() as m:
        m.setattr(agent, "_voice", voice)
        _tick()
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    _tick()
    state = work.read(agent.BASE, ROOT)
    result, = state["results"].values()
    assert not pump
    if mode == "exact":
        assert result["settled"] and not _pending()
    else:
        assert not result.get("shown") and not result.get("settled")
        assert state["reconciliation"] and event["dedup_key"] in _pending()


@pytest.mark.parametrize("switch", ["PRAXIS_LINKED_WORK", "PRAXIS_FORGE_EVENTS"])
def test_fourth_switch_during_turn_preserves_muted_publication(pump, monkeypatch, switch):
    event, _ = _publish(ROOT, 183, awaited=True)
    silent, _ = _publish(ROOT, 184, quiet=True)
    chat = agent.llm.chat
    def off(*a, **kw):
        reply = chat(*a, **kw)
        m.setenv(switch, "off")
        return reply
    with monkeypatch.context() as m:
        m.setattr(agent.llm, "chat", off)
        _tick()
    assert len(pump) == 1 and _pending() == {silent["dedup_key"]}
    assert forge._wake_load_seen() == {ROOT + ":" + event["payload"]["agent_id"]}
    _tick()
    assert len(pump) == 1 and not _pending()
    assert ROOT + ":" + silent["payload"]["agent_id"] in forge._wake_load_seen()


def test_fourth_resume_rejects_changed_closing_control(pump, monkeypatch):
    import run_resume
    rid, manager, event = _interrupt_linked_checkpoint(monkeypatch)
    plan = run_resume.plan_resume(manager, rid)
    plan.checkpoint["work_loop"] = dict(plan.checkpoint.get("work_loop") or {}, control={"action": "done"})
    leased = []
    claim = manager.claim_resume
    def track(*a, **kw):
        leased.append(True)
        return claim(*a, **kw)
    monkeypatch.setattr(manager, "claim_resume", track)
    with pytest.raises((work.Conflict, agent.DurableExecutionError)):
        agent._AgentResumeRuntime(plan)
    assert not leased and not pump
    assert manager.manifest(rid)["status"] == "paused" and event["dedup_key"] in _pending()


@pytest.mark.parametrize("state", ["failed", "cancelled"])
@pytest.mark.parametrize("boundary", ["prepared", "started", "incomplete", "withheld", "legacy"])
def test_sixth_intent_frontier_survives_restart(pump, monkeypatch, boundary, state):
    event, fact = _publish(ROOT, 6301, awaited=True)
    work.observe(agent.BASE, fact, publication=event["id"], wake=agent.forge_wake_key(event))
    manager = agent._runs()
    claim = work_return.reserve(agent.BASE, ROOT, manager, agent.forge_wake_key)
    rid = claim["run_id"]
    ctx = run_context.RunContext.create(run_id=rid, kind="task_window", goal=claim["goal"],
                                        principal_id="praxis:self", scope="owner")
    manager.create(ctx, "private")
    manager.transition(rid, "running")
    work_return.created(agent.BASE, ROOT, manager, rid)
    manager.store_result(rid, json.dumps(dict(messages=[dict(role="user",
                         content=work_return.MARK + claim["bundle"])])),
                         event_kind="model_input", call_id="prepared", name="input",
                         metadata={"wake_keys_v1": claim["wakes"]})
    if boundary in ("started", "withheld", "incomplete"):
        manager.append_event(rid, "model_started", call_id="prepared")
    if boundary == "withheld":
        manager.append_event(rid, "model_failed", call_id="prepared", linked_not_dispatched=True)
    manager.transition(rid, state)
    if boundary == "incomplete":
        # A missing intent in a torn journal is not proof that the intent never existed.
        path = manager.path(rid) / "events.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        assert any(json.loads(line)["kind"] == "model_started" for line in lines)
        path.write_bytes(b"".join(line for line in lines if json.loads(line)["kind"] != "model_started"))
    if boundary == "legacy":
        row = work.read(agent.BASE, ROOT)
        work.hold(row, "unconfirmed presentation", claim["keys"])
        work._save(agent.BASE, row, "uncertain")
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    _tick()
    row = work.read(agent.BASE, ROOT)
    assert not pump and event["dedup_key"] in _pending() and not row["results"][fact["key"]]["shown"]
    if boundary in ("started", "incomplete"):
        assert row["claim"]["run_id"] == rid
        with pytest.raises(work.Conflict):
            _decision("reconcile")
        _tick()
        assert not pump and event["dedup_key"] in _pending()
        return
    if boundary == "legacy":
        assert _decision("reconcile")["action"] == "reconcile"
    else:
        assert row["delivery_state"] == "retryable" and not row["claim"]
        assert row["reconciliation"]["attempt"] == rid
        _tick()
        assert not pump
        assert _decision("continue")["action"] == "continue"
    _tick()
    _tick()
    assert len(pump) == 1 and pump[0][0] != rid and fact["key"] in pump[0][2]
    assert not _pending()


@pytest.mark.parametrize("case", ["ok", "timeout", "two_roots", "ack_error", "silent"])
def test_sixth_one_turn_for_both_forge_routes(pump, monkeypatch, case):
    linked, _ = _publish(ROOT, 6500, awaited=case != "silent", quiet=case == "silent")
    other, _ = _publish(OTHER, 6501)
    if case in ("two_roots", "timeout"):
        _root(LEGACY, linked=True)
        _publish(LEGACY, 6502, awaited=True)
    model = agent.llm.chat
    def during(*a, **kw):
        result = model(*a, **kw)
        if case == "timeout":
            raise TimeoutError("provider response missing")
        return result
    with monkeypatch.context() as patch:
        patch.setattr(agent.llm, "chat", during)
        if case == "ack_error":
            original = work_return.capture
            def interrupted(*a, **kw):
                result = original(*a, **kw)
                if pump:
                    raise OSError("local interruption after call")
                return result
            patch.setattr(work_return, "capture", interrupted)
        _tick()
    assert len(pump) == 1 and not runner._ONE_MIND.locked()
    if case == "silent":
        assert pump[0][1] == (agent.forge_wake_key(other),) and not _pending()
        return
    assert work_return.MARK in pump[0][2] and other["dedup_key"] in _pending()
    assert not events._load_state()["attempts"].get(other["dedup_key"])
    if case == "ok":
        assert linked["dedup_key"] not in _pending()
    _tick()
    assert len(pump) == 2 and pump[-1][1] == (agent.forge_wake_key(other),)
    assert other["dedup_key"] not in _pending()
    _tick()
    if case in ("two_roots", "timeout"):
        assert len(pump) == 3 and work_return.MARK in pump[-1][2] and pump[0][1] != pump[-1][1]
    else:
        assert len(pump) == 2


@pytest.mark.parametrize("mode", ["before", "during", "after", "compact", "exhausted", "repeat"])
def test_tenth_ordinary_review_version(pump, monkeypatch, mode):
    monkeypatch.delenv("PRAXIS_LINKED_WORK", raising=False)
    rid, digest = "review-" + "1"*16, "2"*64
    key = f"forge-review:{OTHER}:{rid}:{digest}"
    def publish(verdict):
        payload = dict(schema="praxis.forge-review-result.v1", task_id=OTHER, review_id=rid,
                       subject_sha256="3"*64, outcome_sha256=digest, review_task_id="code-a1010101",
                       verdict=verdict, status="observed", goal="synthetic")
        return events.emit("forge_review_result", "forge_review", payload, dedup_key=key)
    first = publish("findings")
    if mode == "before":
        publish("clear")
    elif mode == "during":
        turn = agent.forge_event_turn
        def deliver(rows):
            output = turn(rows)
            if rows[0]["id"] == first["id"]:
                publish("clear")
            return output
        monkeypatch.setattr(agent, "forge_event_turn", deliver)
    elif mode == "exhausted":
        for _ in range(events.MAX_DELIVERY_ATTEMPTS):
            events.bump_attempts([key])
    _tick()
    if mode in ("after","compact","exhausted","repeat"):
        publish("findings" if mode == "repeat" else "clear")
    if mode == "compact":
        for i in range(6):
            events.emit("other", "fixture", dedup_key=f"misc-{i}")
        monkeypatch.setattr(events, "KEEP", 1)
        events.compact()
    _tick()
    _tick()
    assert not events.undelivered(work_return.KINDS)
    if mode == "repeat":
        assert len(pump) == 1
    else:
        assert len(pump) == (1 if mode == "exhausted" else 2)
        assert "clear" in pump[-1][2]
        if mode != "exhausted":
            assert "findings" in pump[0][2] and pump[0][1] != pump[-1][1]


def test_fourteenth_decline_before_id_does_not_spend_only_start():
    from unittest.mock import patch
    import test_work_lifecycle_1612 as turns
    import test_work_receipts_1612 as fx
    h = turns.Work('test_actual_worker_event_and_repair_return_once')
    h.setUp()
    try:
        bad = dict(h.start_args, target='absent-test-target')
        with patch.object(forge, '_id', side_effect=AssertionError('premature allocation')):
            refusal = h.start(args=bad)
        assert 'absent' in refusal and not work.roots(h.base)
        with turns.bound(h.ctx, 'coding_session', h.start_args, 'corrected'):
            assert 'linked-' in agent.tool_coding_session(**h.start_args)
        assert h.start(args=bad) == refusal
        assert work.roots(h.base) == [fx.ROOT]
    finally:
        h.doCleanups()


@pytest.mark.parametrize('order', [(1, 2, 3), (2, 3, 1), (3, 1, 2)])
@pytest.mark.parametrize('state', ['recorded', 'deferred'])
def test_fourteenth_version_is_in_the_rendered_line(order, state):
    import work_overview as overview
    import test_work_receipts_1612 as fx
    reviews, checks = [], {}
    for i in (1, 2, 3):
        rid, stand = f'review-{i:016x}', f'code-{i:08x}'
        reviews.append(dict(id=rid, root=fx.ROOT, decision='open', subject_sha256=str(i)*64,
                            previous_review_id=reviews[-1]['id'] if reviews else '', verify_task=stand))
        checks[i] = dict(id=f'verify-{i:08x}', task=stand, root=fx.ROOT, review_id=rid,
                         subject_sha256=str(i)*64, can_finish_wait=True,
                         state='passed_with_skips' if i == 3 else 'passed')
    row = dict(id=fx.ROOT, kind='forge', state=state, reason='fixture', refs=[], ordered=True,
               reviews=reviews, verifications=[checks[i] for i in order], workers=[], work={})
    report = dict(as_of='2026-12-18T12:00:00Z', issues={}, controls=[], omitted=0, items=[row])
    decisions = {fx.ROOT: dict(action='defer', at=report['as_of'])} if state == 'deferred' else {}
    text = overview.render(report, decisions=decisions)
    assert 'verify-00000003 · версия 3 (review-0000000000000003) — завершена с пропусками' in text
    assert 'ещё проверок вне строки: 1' in text
    row['verifications'] = [checks[2]]
    assert 'версия 2' in overview.render(report, decisions=decisions)


@pytest.mark.parametrize('before', [True, False])
def test_fourteenth_disposition_belongs_to_a_specific_set_of_answers(before):
    import test_work_receipts_1612 as fx
    import test_work_revision_1612 as rev
    case = rev.Acceptance('test_f1_verification_changed_after_reservation')
    case.setUp()
    try:
        h = case.h
        h.review_event()
        for tid in (fx.ROOT, fx.CHILD):
            fx.change(h.tasks/tid/'task.json', status='active')
        marker = json.loads(h.marker.read_bytes())
        outcome = marker['outcome']
        digest = fx.canonical([] if before else outcome['critics'])
        fx.save(h.review/'author-disposition.json', dict(decision='accept',
                subject_sha256=outcome['subject_sha256'], critic_evidence_sha256=digest))
        import work_overview as overview
        fs = overview._Files(h.base)
        record, = overview._reviews(fs, fx.ROOT, overview._tasks(fs))
        assert record['outcome'] == 'findings' and record['decision'] == 'accept'
        assert bool(record.get('decision_note')) is before
    finally:
        case.doCleanups()


@pytest.mark.parametrize('fault', ['exit', 'command', 'stop', 'contradiction', 'custody'])
def test_fourteenth_incomplete_binding_does_not_authorize_unproved_exit(fault):
    import test_work_receipts_1612 as fx
    import test_work_revision_1612 as rev
    case = rev.Acceptance('test_f1_verification_changed_after_reservation')
    case.setUp()
    try:
        h = case.h
        fx.ReceiptTest.verification(h)
        folder = h.review / 'verification'
        (folder/'evidence/report.json').unlink()
        unit = h.tasks/fx.STAND/'verifications'/fx.VID
        check = dict(id='c1', command='other' if fault == 'command' else 'tests',
                     status='passed', exit=int(fault == 'exit'),
                     custody=dict(spawned=True, group_exit_verified=fault != 'custody'))
        sha = fx.change(unit/'result.json', finished='T1', failed=0, skipped=0, passed=1, checks=[check])
        if fault == 'stop':
            (unit/'stop-request.json').touch()
        if fault != 'contradiction':
            fx.change(folder/'report.json', result_sha256=sha)
        import test_work_lifecycle_1612 as turns
        args = dict(kind='wake', goal='Inspect', after_forge_task=fx.STAND, after_forge_agent=fx.VID)
        with turns.bound(h.ctx, 'remind_self', args, 'wait-invalid'):
            target = json.loads(agent.tool_remind_self(**args))['target']
        h.pump()
        assert not h.voices and not h.row()['results'] and target in h.row()['waits']
    finally:
        case.doCleanups()


def test_first_timeout_keeps_linked_claim_and_checkpoint(pump, monkeypatch):
    event, fact = _publish(ROOT, 9902, awaited=True)
    def lost(*args, **kwargs):
        raise TimeoutError("lost first response")
    monkeypatch.setattr(agent.llm, "chat", lost)
    _tick()
    row = work.read(agent.BASE, ROOT)
    rid = row["claim"]["run_id"]
    assert agent._runs().manifest(rid)["status"] == "paused"
    _tick()
    assert work.read(agent.BASE, ROOT)["claim"]["run_id"] == rid
    assert event["dedup_key"] in _pending()
    assert not row["results"][fact["key"]].get("settled")
