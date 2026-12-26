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


def _pending_narration(monkeypatch):
    import telegram_outbox
    path = forge.TASKS_DIR / ROOT / "task.json"
    _write(path, dict(json.loads(path.read_bytes()), origin_chat="42"))
    _publish(ROOT, 973, awaited=True)
    manager = agent._runs()
    store = manager.store_result
    runs = []
    args = dict(task_id=ROOT, text="local evidence")
    call = "narration"
    class Interrupted(BaseException):
        pass
    def persist(rid, data, **kw):
        result = store(rid, data, **kw)
        if kw.get("event_kind") == "model_output":
            runs.append(rid)
            raise Interrupted
        return result
    def reply(*a, **kw):
        block = dict(type="tool_use", name="narrate", id=call, input=args)
        return agent.llm.LLMResponse(stop_reason="tool_use", blocks=[block])
    with monkeypatch.context() as m:
        m.setattr(agent.llm, "chat", reply)
        m.setattr(manager, "store_result", persist)
        with pytest.raises(Interrupted):
            _tick()
    rid, = runs
    key = f"telegram-outbox:{rid}:tool:{call}"
    manager.start_tool(rid, call, "narrate", args, side_effect=True, idempotency_key=key)
    folder = agent.BASE / "outbox"
    box = telegram_outbox.TelegramOutbox(folder, max_attempts=1)
    entry = box.prepare_text(key, peer_id=42, text=args["text"], run_id=rid,
                             call_id=call, purpose="tool:narrate")
    agent.run_direct_outbox_prepared(entry)
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    box = telegram_outbox.TelegramOutbox(folder, max_attempts=1)
    monkeypatch.setattr(runner, "_DIRECT_OUTBOX", box)
    monkeypatch.setattr(runner, "_DIRECT_OUTBOX_RECOVERY", {})
    monkeypatch.setattr(runner, "_DIRECT_OUTBOX_HELD", {})
    monkeypatch.setattr(runner, "_frozen_refusal", lambda *args: "")
    monkeypatch.setattr(runner.addressed_replies, "record_outbox", lambda *a: None)
    assert agent.direct_outbox_prepared(entry)
    return box, entry


@pytest.mark.parametrize("mode", ["missing", "resolver_error", "post_wire"])
def test_third_review_attempt_budget_only_after_wire(pump, monkeypatch, mode):
    from types import SimpleNamespace
    box, entry = _pending_narration(monkeypatch)
    crossed = []
    async def resolve(_peer):
        if mode == "resolver_error":
            raise OSError("local lookup failed")
        return None if mode == "missing" else SimpleNamespace(id=42)
    async def send(*args, **kwargs):
        await kwargs["before_send"]()
        crossed.append(True)
        raise TimeoutError("outcome unknown")
    monkeypatch.setattr(runner, "_resolve_entity", resolve)
    monkeypatch.setattr(runner, "_send_message_idempotent", send)
    monkeypatch.setattr(runner, "_settle_direct_outbox_dead_letter", lambda *a, **kw: True)
    async def run():
        try:
            await runner._send_direct_outbox_entry(entry)
        except agent.DurableSideEffectPending:
            pass
        except Exception as exc:
            await runner._retry_direct_outbox_entry(entry, exc)
    asyncio.run(run())
    state = box.get(entry["key"])
    if mode == "post_wire":
        assert crossed == [True] and state["state"] == "dead_letter" and state["attempts"] == 1
    else:
        assert not crossed and state["state"] == "pending" and state["attempts"] == 0
        assert not box.dead_letters() and entry["key"] not in runner._DIRECT_OUTBOX_RECOVERY


@pytest.mark.parametrize("mode", ["origin", "resolved", "stop", "pilot", "events", "none"])
def test_third_review_recheck_linked_narration_at_wire(pump, monkeypatch, mode):
    from types import SimpleNamespace
    box, entry = _pending_narration(monkeypatch)
    sent, reached = [], []
    async def send(*args, **kwargs):
        reached.append(True)
        if mode == "origin":
            path = forge.TASKS_DIR / ROOT / "task.json"
            _write(path, dict(json.loads(path.read_bytes()), origin_chat="-100101__topic__4"))
        elif mode == "resolved":
            monkeypatch.setattr(forge, "task_origin", lambda tid: "-100101__topic__4")
        elif mode == "stop":
            _write(forge.TASKS_DIR / ROOT / "control.json", dict(action="stop"))
        elif mode == "pilot":
            monkeypatch.setenv("PRAXIS_LINKED_WORK", "off")
        elif mode == "events":
            monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        await kwargs["before_send"]()
        sent.append(True)
        return SimpleNamespace(id=92), entry["random_id"]
    monkeypatch.setattr(runner, "_send_message_idempotent", send)
    async def run():
        try:
            await runner._send_direct_outbox_entry(entry, entity=SimpleNamespace(id=42))
        except agent.DurableSideEffectPending:
            pass
    asyncio.run(run())
    assert reached == [True]
    state = box.get(entry["key"])
    if mode == "none":
        assert sent == [True] and state["state"] == "accepted"
    else:
        assert not sent and state["state"] == "pending" and state["attempts"] == 0


@pytest.mark.parametrize("mode", ["matching", "unrelated", "human"])
def test_transport_pause_is_bound_to_linked_call(pump, monkeypatch, mode):
    box, entry = _pending_narration(monkeypatch)
    rid = entry["run_id"]
    details = dict(call_id=entry["call_id"], idempotency_key=entry["key"])
    if mode == "unrelated":
        details["call_id"] = "some-other-call"
    reason = "owner pause" if mode == "human" else "durable narrate intent awaits Telegram acceptance"
    agent._runs().transition(rid, "paused", expected="running", reason=reason, details=details)
    monkeypatch.setattr(agent, "_RUN_MANAGER", run_manager.RunManager(agent.BASE))
    if mode == "matching":
        assert agent.direct_outbox_prepared(entry)
    else:
        with pytest.raises(agent.DurableSideEffectPending):
            runner._require_direct_outbox_proof(entry, final=True)
    assert box.get(entry["key"])["state"] == "pending"


def test_transport_prewire_failed_release_keeps_exact_marker_off_retry_path(pump, monkeypatch):
    box, entry = _pending_narration(monkeypatch)
    key = entry["key"]
    async def absent(_peer):
        return None
    def fail(*args, **kw):
        raise OSError("release journal unavailable")
    monkeypatch.setattr(runner, "_resolve_entity", absent)
    with monkeypatch.context() as m:
        m.setattr(box, "recover_attempt", fail)
        with pytest.raises(agent.DurableSideEffectPending):
            asyncio.run(runner._send_direct_outbox_entry(entry))
    state = box.get(key)
    assert state["state"] == "in_flight" and state["attempts"] == 0
    assert runner._DIRECT_OUTBOX_RECOVERY[key][1] == state["attempt_event_id"]
    asyncio.run(runner._recover_direct_outbox_markers())
    assert key not in runner._DIRECT_OUTBOX_RECOVERY
    assert box.get(key)["state"] == "pending" and box.get(key)["attempts"] == 0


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


@pytest.mark.parametrize("decision", ["block", "defer"])
def test_fourth_explicit_resume_can_release_exact_pending_intent(pump, monkeypatch, decision):
    box, entry = _pending_narration(monkeypatch)
    rid = entry["run_id"]
    manager = agent._runs()
    manager.transition(rid, "paused", expected="running",
                       reason="durable narrate intent awaits Telegram acceptance",
                       details=dict(call_id=entry["call_id"], idempotency_key=entry["key"]))
    assert agent.direct_outbox_prepared(entry)
    _decision(decision)
    with pytest.raises(agent.DurableSideEffectPending):
        runner._require_direct_outbox_proof(entry, final=True)
    assert work_return.capture(agent.BASE, ROOT, manager, rid) != "uncertain"
    assert _decision("resume")["action"] == "resume"
    assert work.read(agent.BASE, ROOT)["claim"]["run_id"] == rid
    assert agent.direct_outbox_prepared(entry)
    assert box.get(entry["key"])["attempts"] == 0 and not pump


@pytest.mark.parametrize("mode", ["stop", "origin", "pilot", "events", "wrong_user", "wrong_chat", "exact"])
def test_fourth_transport_final_journal_and_actual_request_peer(pump, monkeypatch, mode):
    from telethon.tl import types
    from types import SimpleNamespace
    box, entry = _pending_narration(monkeypatch)
    sent, reads = [], []
    class Client:
        async def get_input_entity(self, entity):
            if mode == "wrong_chat":
                return types.InputPeerChat(chat_id=42)
            return types.InputPeerUser(user_id=43 if mode == "wrong_user" else 42, access_hash=100)
        async def _parse_message_text(self, text, _):
            return text, []
        def _get_response_message(self, *_):
            return SimpleNamespace(id=84)
        async def __call__(self, request):
            sent.append(request.peer)
            return object()
    journal = runner._journal_row
    async def race(*args, **kwargs):
        current = await journal(*args, **kwargs)
        if current and current["state"] == "in_flight":
            reads.append(True)
            if len(reads) == 2:
                if mode == "origin":
                    monkeypatch.setattr(forge, "task_origin", lambda tid: "-100101__topic__4")
                if mode == "stop":
                    _write(forge.TASKS_DIR / ROOT / "control.json", dict(action="stop"))
                if mode in ("pilot", "events"):
                    monkeypatch.setenv("PRAXIS_LINKED_WORK" if mode == "pilot" else "PRAXIS_FORGE_EVENTS", "off")
        return current
    monkeypatch.setattr(runner, "client", Client())
    monkeypatch.setattr(runner, "_journal_row", race)
    try:
        asyncio.run(runner._send_direct_outbox_entry(entry, entity=42))
    except agent.DurableSideEffectPending:
        pass
    current = box.get(entry["key"])
    if mode == "exact":
        assert len(sent) == 1 and sent[0].user_id == 42 and current["state"] == "accepted"
    else:
        if not mode.startswith("wrong"):
            assert len(reads) >= 2
        assert not sent and current["state"] == "pending" and current["attempts"] == 0


@pytest.mark.parametrize("tool", ["send_message", "reply", "send_file", "send_media"])
@pytest.mark.parametrize("mode", ["user", "chat", "late", "exact"])
def test_fifth_actual_direct_destination(pump, monkeypatch, tool, mode):
    from telethon.tl import types
    from types import SimpleNamespace
    import telegram_outbox
    box = telegram_outbox.TelegramOutbox(agent.BASE/"box", max_attempts=1)
    args = dict(idempotency_key="fixture:direct", peer_id=42, run_id="fixture",
                call_id="call", purpose="tool:"+tool)
    if tool in ("send_message", "reply"):
        entry = box.prepare_text(text="test", reply_to=52 if tool == "reply" else None, **args)
    else:
        file = agent.BASE / "example.txt"
        file.write_text("test")
        entry = box.prepare_file(source=file, visible_filename=file.name, mime="text/plain",
                                 caption="document", **args)
    sent, parsed = [], []
    peer = types.InputPeerChat(42) if mode == "chat" else types.InputPeerUser(43 if mode == "user" else 42, 1)
    class Client:
        async def get_input_entity(self, ref):
            return peer
        async def _file_to_media(self, *a, **kwargs):
            return None, types.InputMediaEmpty(), None
        async def _parse_message_text(self, text, _):
            parsed.append(True)
            return text, []
        def _get_response_message(self, *_):
            return SimpleNamespace(id=53)
        async def __call__(self, request):
            sent.append(request.peer)
            return object()
    journal = runner._journal_row
    async def read(key):
        row = await journal(key)
        if mode == "late" and parsed:
            peer.user_id = 43
        return row
    monkeypatch.setattr(runner, "client", Client())
    monkeypatch.setattr(runner, "_journal_row", read)
    monkeypatch.setattr(runner, "_DIRECT_OUTBOX", box)
    monkeypatch.setattr(runner, "_run_cancel_requested", lambda *_: False)
    monkeypatch.setattr(runner, "_frozen_refusal", lambda *_: "")
    monkeypatch.setattr(runner.addressed_replies, "record_outbox", lambda *a: None)
    monkeypatch.setattr(agent, "direct_outbox_prepared", lambda *a, **k: True)
    try:
        asyncio.run(runner._send_direct_outbox_entry(entry, entity=42))
    except agent.DurableSideEffectPending:
        pass
    row = box.get(entry["key"])
    if mode == "exact":
        assert len(sent) == 1 and sent[0].user_id == 42 and row["state"] == "accepted"
    else:
        assert not sent and row["state"] == "pending" and row["attempts"] == 0


@pytest.mark.parametrize("mode", ["edit", "delete", "absent", "supersede", "exact"])
def test_fifth_owner_notification_tracks_source_and_queue(pump, monkeypatch, mode):
    ledger = runner.telegram_followups.FollowUpLedger(agent.BASE/"followups.json")
    deliveries = runner.owner_delivery.OwnerDeliveryLedger(agent.BASE/"owner/events.jsonl")
    item = ledger.create(target_ref="-1001", target_label="Room", target_peer_id=-1001,
                         target_user_id=None, sent_message_id=50, request_text="notice",
                         notify_owner=True, notice_source="owner", sent_at=1)
    answered = ledger.observe_incoming(peer_id=-1001, sender_id=7, sender_name="Alice",
        message_id=51, reply_to_message_id=50, text="A", received_at=2)
    row = deliveries.emit("followup_answer", title="Alice ответил(а) в Room", body="A",
        correlation={"followup_id": item["id"]}, dedupe_key="queued:"+item["id"],
        provenance=dict(source="telegram_followups", source_id=item["id"],
                        revision_source_id=answered["response"]["revision_source_id"]))
    monkeypatch.setattr(runner.owner_delivery, "LEDGER", deliveries)
    monkeypatch.setattr(runner.telegram_followups, "LEDGER", ledger)
    monkeypatch.setattr(runner, "_owner_dm", lambda: (42, ""))
    sent = []
    async def send(*args, before_send, **kwargs):
        if mode == "edit":
            ledger.revise_response(peer_id=-1001, message_id=51, text="B",
                revision_source_id="51:edit:2026-08-20T08:00:02Z:new", observed_at=3, revision_order=2)
        elif mode == "delete":
            ledger.delete_response(peer_id=-1001, message_id=51, observed_at=3)
        elif mode == "absent":
            monkeypatch.setattr(ledger, "get", lambda *_: None)
        elif mode == "supersede":
            deliveries.transition(row["id"], "superseded", expected_revision=row["revision"])
        await before_send()
        sent.append(args)
        return type("Message", (), {"id": 52})(), 1
    monkeypatch.setattr(runner, "_send_message_idempotent", send)
    asyncio.run(runner._deliver_owner_item(row))
    assert len(sent) == int(mode == "exact")
    assert (deliveries.get(row["id"])["status"] == "delivered") == (mode == "exact")


@pytest.mark.parametrize("mode", ["missing", "bare", "redirect", "resolved", "pause", "stop", "linked",
                                 "file", "raw", "raw_stop", "late", "exact", "raw_exact"])
def test_fifth_owner_rpc_requires_active_bound_tool(pump, monkeypatch, mode):
    from test_owner_telegram import Client
    from test_work_lifecycle_1612 import bound, turn
    from owner_telegram_service import OwnerTelegram
    from telethon import types
    manager = agent._runs()
    if mode == "linked":
        _, entry = _pending_narration(monkeypatch)
        manager = agent._runs()
        ctx = manager.context(entry["run_id"])
    else:
        ctx = turn()
        manager.create(ctx, "synthetic owner-tool invocation")
        manager.transition(ctx.run_id, "running")
    method, args = "yegor_send", dict(chat="42", text="synthetic")
    if mode.startswith("raw"):
        method = "yegor_mtproto"
        args = dict(action="call", request="functions.help.GetConfigRequest")
    if mode == "file":
        method = "yegor_media"
        path = agent.BASE / "media" / "sample.txt"
        path.parent.mkdir(exist_ok=True)
        path.write_text("synthetic")
        args = dict(action="send", chat="42", path=str(path))
    client = Client(42)
    service = OwnerTelegram(client, 42, agent.BASE/"owner", agent.BASE/"media")
    service.state = "ready"
    if mode != "missing":
        manager.start_tool(ctx.run_id, "owner-call", method, args, side_effect=True)
    saved = []
    async def parse(text, _):
        if mode == "pause":
            manager.request_pause(ctx.run_id, actor="owner")
        if mode == "stop":
            manager.request_cancel(ctx.run_id, actor="owner")
        if mode == "linked":
            _write(forge.TASKS_DIR/ROOT/"control.json", dict(action="stop"))
        return text, []
    async def resolve(ref):
        return types.InputPeerChat(42)
    async def encode(*a, **kw):
        manager.request_pause(ctx.run_id, actor="owner")
        return None, types.InputMediaEmpty(), None
    client._parse_message_text = parse
    if mode == "resolved":
        client.get_input_entity = resolve
    if mode == "file":
        client._file_to_media = encode
    if mode == "raw_stop":
        original = service.dispatcher.caller
        async def interrupted(request):
            manager.request_cancel(ctx.run_id, actor="owner")
            return await original(request)
        service.dispatcher.caller = interrupted
    def adapter(tool, params, execution):
        if mode == "redirect":
            params = dict(params, chat="43")
        if mode in ("bare", "raw"):
            execution = dict(run_id=ctx.run_id, call_id="owner-call")
        if mode == "late":
            saved.append((tool, params, execution))
            return dict(status="in_doubt")
        return asyncio.run(service.handle(tool, params, execution))
    monkeypatch.setattr(agent.owner_telegram_rpc, "run_tool_script", adapter)
    with bound(ctx, method, args, "owner-call"):
        result = json.loads(agent._owner_telegram_tool(method, **args))
    if mode == "late":
        result = asyncio.run(service.handle(*saved[0]))
    if mode in ("exact", "raw_exact"):
        assert len(client.calls) == 1 and result["status"] == "ok"
    else:
        assert not client.calls and result["status"] != "ok"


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


def _sixth_threads():
    ledger = runner.telegram_followups.FollowUpLedger(agent.BASE/"followups.json")
    rows = [ledger.create(target_ref="7", target_label="Alice", target_peer_id=7,
             target_user_id=7, sent_message_id=n, request_text="followup", sent_at=n,
             notify_owner=n in (10, 20), notice_source="owner" if n < 30 else "")
            for n in (10, 20, 30)]
    return ledger, [row["id"] for row in rows]


def _sixth_change(ledger, deleted):
    if deleted:
        return ledger.delete_response(peer_id=7, message_id=51, observed_at=53)
    return ledger.revise_response(peer_id=7, message_id=51, text="B",
        revision_source_id="51:edit:2026-08-20T08:00:02Z:new", observed_at=52, revision_order=2)


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("timing", ["before", "after", "queued", "legacy", "already_sent"])
def test_sixth_one_reply_many_threads(pump, monkeypatch, timing, deleted):
    ledger, ids = _sixth_threads()
    if timing == "before":
        _sixth_change(ledger, deleted)
    answer = ledger.observe_incoming(peer_id=7, sender_id=7, message_id=51, text="A", received_at=51)
    assert answer["id"] == ids[-1]
    if timing == "already_sent":
        assert ledger.mark_notified(ids[1], at=51.5)
    if timing == "legacy":
        # A previous writer updated the first trace alone. Repair on read,
        # even if Telegram never replays that edit.
        data = json.loads(ledger.path.read_bytes())
        row = data["items"][0]
        source = "51:delete" if deleted else "51:edit:2026-08-20T08:00:02Z:new"
        revision = dict(source_id=source, observed_at=52, kind="deletion" if deleted else "edit")
        if deleted:
            row["response"].update(deleted=True, deleted_at=52)
            row["status"] = "response_deleted"
        else:
            revision["text"] = "B"
        row["response"]["revisions"].append(revision)
        row["response"].update(revision_source_id=source, revision_order=2, text="" if deleted else "B")
        _write(ledger.path, data)
    if timing in ("after", "already_sent"):
        updated = _sixth_change(ledger, deleted)
        assert updated and updated["id"] == ids[1]
    if timing == "queued":
        assert [n["id"] for n in ledger.pending_notifications()] == [ids[1]]
        deliveries = runner.owner_delivery.OwnerDeliveryLedger(agent.BASE/"owner/events.jsonl")
        row = deliveries.emit("followup_answer", title="Alice ответил(а)", body="A",
            correlation={"followup_id": ids[1]}, dedupe_key="queued:"+ids[1],
            provenance=dict(source="telegram_followups", source_id=ids[1], revision_source_id="51"))
        monkeypatch.setattr(runner.owner_delivery, "LEDGER", deliveries)
        monkeypatch.setattr(runner.telegram_followups, "LEDGER", ledger)
        monkeypatch.setattr(runner, "_owner_dm", lambda: (42, ""))
        sent = []
        async def send(*a, before_send, **kw):
            _sixth_change(ledger, deleted)
            await before_send()
            sent.append(a)
            return type("Message", (), {"id": 64})(), 1
        monkeypatch.setattr(runner, "_send_message_idempotent", send)
        asyncio.run(runner._deliver_owner_item(row))
        assert not sent and deliveries.get(row["id"])["status"] == "superseded"
    ledger = type(ledger)(ledger.path)
    seen = [ledger.get(i) for i in ids]
    assert [r["response"]["text"] for r in seen] == ["" if deleted else "B"]*3
    assert len({r["response"]["revision_source_id"] for r in seen}) == 1
    for r in seen:
        assert [v["kind"] for v in r["response"]["revisions"]] == [
            "message", "deletion" if deleted else "edit"]
    assert _sixth_change(ledger, deleted) is None
    assert ledger.revise_response(peer_id=7, message_id=51, text="old",
        revision_source_id="51:edit:2026-08-20T08:00:01Z:old", revision_order=1) is None
    if timing == "already_sent":
        assert seen[1]["status"] == "notified" and seen[1]["notified_at"] == 51.5
    expected = [] if deleted or timing == "already_sent" else [ids[1]]
    assert [r["id"] for r in ledger.pending_notifications()] == expected
    assert not ledger.mark_notified(ids[1], expected_source="51")


def test_sixth_pending_edits_match_message_and_peer(pump):
    ledger, ids = _sixth_threads()
    _sixth_change(ledger, False)
    # Exact reply to an older question. The pending edit was provisionally
    # attached to the newest question before Telegram supplied reply_to.
    first = ledger.observe_incoming(peer_id=7, sender_id=7, message_id=51, text="A",
                                    reply_to_message_id=10, received_at=51)
    second = ledger.observe_incoming(peer_id=7, sender_id=7, message_id=52, text="C", received_at=52)
    assert (first["id"], first["response"]["text"]) == (ids[0], "B")
    assert (second["id"], second["response"]["text"]) == (ids[-1], "C")


def test_sixth_disarm_after_queue_stops_the_selected_carrier(pump, monkeypatch):
    ledger, ids = _sixth_threads()
    ledger.observe_incoming(peer_id=7, sender_id=7, message_id=51, text="A", received_at=51)
    deliveries = runner.owner_delivery.OwnerDeliveryLedger(agent.BASE/"owner/events.jsonl")
    row = deliveries.emit("followup_answer", title="Alice ответил(а)", body="A",
        correlation={"followup_id": ids[1]}, dedupe_key="queued:"+ids[1],
        provenance=dict(source="telegram_followups", source_id=ids[1], revision_source_id="51"))
    monkeypatch.setattr(runner.owner_delivery, "LEDGER", deliveries)
    monkeypatch.setattr(runner.telegram_followups, "LEDGER", ledger)
    monkeypatch.setattr(runner, "_owner_dm", lambda: (42, ""))
    sent = []
    async def send(*a, before_send, **kw):
        ledger.set_notice(ids[1], False)
        await before_send()
        sent.append(a)
        return type("Message", (), {"id": 64})(), 1
    monkeypatch.setattr(runner, "_send_message_idempotent", send)
    asyncio.run(runner._deliver_owner_item(row))
    assert not sent and deliveries.get(row["id"])["status"] == "superseded"


def test_sixth_sweep_has_no_notice_for_own_reply(pump):
    ledger, ids = _sixth_threads()
    ledger.observe_incoming(peer_id=7, sender_id=7, message_id=51, text="A",
                             received_at=51, sender_is_owner=True)
    assert not ledger.pending_notifications()
    assert all(ledger.get(i)["notice_skipped"] for i in ids)


@pytest.mark.parametrize("control", ["pause", "cancel", "force", "panic", "post_claim_panic", "none"])
def test_sixth_control_at_one_use_claim(pump, monkeypatch, control):
    import subprocess
    import sys
    from pathlib import Path
    import owner_telegram_rpc as rpc
    from test_owner_telegram import Client
    from owner_telegram_service import OwnerTelegram
    from test_work_lifecycle_1612 import turn
    manager = agent._runs()
    ctx = turn()
    rid = ctx.run_id
    manager.create(ctx, "private")
    manager.transition(rid, "running")
    client = Client(42)
    service = OwnerTelegram(client, 42, agent.BASE/"owner", agent.BASE/"media")
    service.state = "ready"
    method = "yegor_send"
    args = dict(chat="42", text="synthetic")
    manager.start_tool(rid, "ticket", method, args, side_effect=True)
    check, compare, unlink = rpc.Invocation.check, rpc.hmac.compare_digest, Path.unlink
    committing = False
    changed = []
    def enter(self, *, consume=False):
        nonlocal committing
        committing = consume
        try:
            return check(self, consume=consume)
        finally:
            committing = False
    def commit_in_another_process():
        code = """
import run_manager, step_control, sys
manager = run_manager.RunManager()
rid, control = sys.argv[1:]
if control == "pause": manager.request_pause(rid, actor="owner")
elif control == "cancel": manager.request_cancel(rid, actor="owner")
elif control == "force": step_control.publish_cancel(rid, "test", base=manager.base)
elif "panic" in control: (manager.base / "memory/.panic").touch()
else: assert control == "none"
"""
        subprocess.run([sys.executable, "-B", "-c", code, rid, control], check=True, timeout=8)
        changed.append(control)
    def on_proof(*a):
        equal = compare(*a)
        if committing and not changed and control != "post_claim_panic":
            commit_in_another_process()
        return equal
    def on_unlink(path, *a, **kw):
        result = unlink(path, *a, **kw)
        if committing and path.name.startswith(".owner-rpc-") and control == "post_claim_panic":
            commit_in_another_process()
        return result
    monkeypatch.setattr(rpc.Invocation, "check", enter)
    monkeypatch.setattr(rpc.hmac, "compare_digest", on_proof)
    monkeypatch.setattr(Path, "unlink", on_unlink)
    with rpc.authorize(manager, dict(run_id=rid, call_id="ticket"), method, args, args) as identity:
        result = asyncio.run(service.handle(method, args, identity))
        assert changed == [control]
        assert len(client.calls) == int(control == "none")
        assert (result["status"] == "ok") == (control == "none")
    assert not list(manager.path(rid).glob(".owner-rpc-*"))
    assert not list((manager.base / "memory").glob(".owner-rpc-*"))


def _seventh_client(rid, method, args, call="claim"):
    from owner_telegram_service import OwnerTelegram
    from test_owner_telegram import Client
    from test_work_lifecycle_1612 import turn
    manager = agent._runs()
    if rid is None:
        ctx = turn()
        rid = ctx.run_id
        manager.create(ctx, "private")
        manager.transition(rid, "running")
    client = Client(42)
    service = OwnerTelegram(client, 42, agent.BASE/"owner", agent.BASE/"media")
    service.state = "ready"
    manager.start_tool(rid, call, method, args, side_effect=True)
    return manager, dict(run_id=rid, call_id=call), service


@pytest.mark.parametrize("control", ["pause", "stop", "none"])
def test_seventh_forge_control_before_claim(pump, monkeypatch, control):
    import owner_telegram_rpc as rpc
    path = forge.TASKS_DIR / ROOT / "task.json"
    _write(path, dict(json.loads(path.read_bytes()), status="active"))
    _, linked = _pending_narration(monkeypatch)
    method = "yegor_send"
    args = dict(chat="42", text="synthetic")
    manager, execution, service = _seventh_client(linked["run_id"], method, args)
    checking = []
    changed = []
    original_check, active = rpc.Invocation.check, rpc._active_locked
    def check(self, *, consume=False):
        checking.append(consume)
        return original_check(self, consume=consume)
    def late(*params, **kw):
        row = active(*params, **kw)
        if checking and checking[-1] and not kw.get("readonly") and not changed:
            if control != "none":
                forge._control_task(ROOT, control)
                assert json.loads((path.parent / "control.json").read_bytes())["action"] == control
            changed.append(control)
        return row
    monkeypatch.setattr(forge, "_units", lambda *_: [])
    monkeypatch.setattr(rpc.Invocation, "check", check)
    monkeypatch.setattr(rpc, "_active_locked", late)
    with rpc.authorize(manager, execution, method, args, args) as identity:
        result = asyncio.run(service.handle(method, args, identity))
    assert changed == [control]
    assert len(service.client.calls) == int(control == "none")
    assert (result["status"] == "ok") == (control == "none")


@pytest.mark.parametrize("mode", ["issued_twice", "restart", "lost_response", "fresh"])
def test_seventh_durable_raw_admission(pump, mode):
    import owner_telegram_rpc as rpc
    import contextlib
    method = "yegor_mtproto"
    args = dict(action="call", request="functions.help.GetConfigRequest")
    manager, execution, service = _seventh_client(None, method, args)
    with contextlib.ExitStack() as stack:
        if mode == "issued_twice":
            other = stack.enter_context(rpc.authorize(manager, execution, method, args, args))
        with rpc.authorize(manager, execution, method, args, args) as first:
            if mode == "lost_response":
                # The writer has granted dispatch. A restart cannot infer what happened next.
                rpc.Invocation(first, method, args).check(consume=True)
            else:
                assert asyncio.run(service.handle(method, args, first))["status"] == "ok"
        if mode != "issued_twice":
            manager = run_manager.RunManager(agent.BASE)
            if mode == "fresh":
                execution = dict(execution, call_id="fresh")
                manager.start_tool(execution["run_id"], "fresh", method, args, side_effect=True)
            other = stack.enter_context(rpc.authorize(manager, execution, method, args, args))
        status = asyncio.run(service.handle(method, args, other))["status"]
    assert status == ("ok" if mode == "fresh" else "in_doubt")
    assert len(service.client.calls) == int(mode != "lost_response") + int(mode == "fresh")


@pytest.mark.parametrize("mode", ["second", "pause", "stop", "normal"])
def test_seventh_upload_is_already_admitted(pump, mode):
    import owner_telegram_rpc as rpc
    path = agent.BASE / "media" / "example.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("synthetic")
    method = "yegor_media"
    args = dict(action="send", chat="42", path=str(path))
    manager, execution, service = _seventh_client(None, method, args)
    _, _, competing = _seventh_client(execution["run_id"], method, args)
    uploads, attempts = [], []
    original = service.client._file_to_media
    async def upload(*a, **kw):
        uploads.append("first")
        if mode == "second":
            with rpc.authorize(manager, execution, method, args, args) as another:
                attempts.append(await competing.handle(method, args, another))
        if mode == "pause":
            manager.request_pause(execution["run_id"], actor="owner")
        if mode == "stop":
            manager.request_cancel(execution["run_id"], actor="owner")
        return await original(*a, **kw)
    async def second(*a, **kw):
        uploads.append("second")
        return await original(*a, **kw)
    service.client._file_to_media = upload
    competing.client._file_to_media = second
    with rpc.authorize(manager, execution, method, args, args) as identity:
        result = asyncio.run(service.handle(method, args, identity))
    assert uploads == ["first"]
    assert not competing.client.calls
    if mode == "second":
        assert attempts[0]["status"] == "in_doubt"
    if mode in ("stop", "pause"):
        assert result["status"] == "in_doubt" and "withheld" in result["reason"]
    assert len(service.client.calls) == int(mode in ("normal", "second"))
    assert (result["status"] == "ok") == bool(service.client.calls)


@pytest.mark.skipif(os.name != "posix", reason="POSIX flock")
def test_seventh_same_lock_excludes_control_and_claim(pump, monkeypatch):
    import fcntl
    import owner_telegram_rpc as rpc
    from pathlib import Path
    path = forge.TASKS_DIR / ROOT / "task.json"
    _write(path, dict(json.loads(path.read_bytes()), status="active"))
    _, linked = _pending_narration(monkeypatch)
    method = "yegor_send"
    args = dict(chat="42", text="synthetic")
    manager, execution, service = _seventh_client(linked["run_id"], method, args)
    observed = []
    def held():
        with (path.parent / "control.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False
    unlink, publish = Path.unlink, forge._atomic_json
    def claim(p, *a, **kw):
        if p.name.startswith(".owner-rpc-") and p.exists():
            observed.append(("admit", held()))
        return unlink(p, *a, **kw)
    def write(p, obj):
        if p == path.parent / "control.json":
            observed.append((obj["action"], held()))
        return publish(p, obj)
    monkeypatch.setattr(Path, "unlink", claim)
    monkeypatch.setattr(forge, "_units", lambda *_: [])
    monkeypatch.setattr(forge, "_atomic_json", write)
    with rpc.authorize(manager, execution, method, args, args) as identity:
        assert asyncio.run(service.handle(method, args, identity))["status"] == "ok"
    assert not held()
    for action in ("pause", "resume", "stop"):
        forge._control_task(ROOT, action)
        assert not held()
    assert observed == [(action, True) for action in ("admit", "pause", "resume", "stop")]


@pytest.mark.parametrize("mode", ["none", "type", "value", "rpc", "flood", "login", "outbox", "before"])
def test_eighth_attachment_failure_boundary(pump, mode):
    from telethon import errors
    import owner_telegram_rpc as rpc
    path = agent.BASE / "media" / "example.txt"
    path.parent.mkdir(exist_ok=True)
    path.write_text("synthetic")
    method = "yegor_send" if mode in ("value", "before") else "yegor_media"
    args = dict(chat="42", path=str(path))
    if method == "yegor_media":
        args["action"] = "send"
    manager, execution, service = _seventh_client(None, method, args)
    uploads = []
    original = service.client._file_to_media
    async def upload(*a, **kw):
        uploads.append("bytes may have left")
        if mode == "none":
            return None, None, False
        if mode == "type":
            raise TypeError("private detail")
        if mode == "rpc":
            raise errors.BadRequestError(None, "private detail")
        if mode == "flood":
            raise errors.FloodWaitError(None, capture=30)
        if mode == "login":
            raise errors.UnauthorizedError(None, "private detail")
        if mode == "outbox":
            return await original(*a, **kw)
        raise ValueError("private detail")
    def fail(*a, **kw):
        raise ValueError("private detail")
    service.client._file_to_media = upload
    if mode == "outbox":
        service.outbox.mark_accepted = fail
    if mode == "before":
        service._check_destination = fail
    def attempt():
        with rpc.authorize(manager, execution, method, args, args) as identity:
            return asyncio.run(service.handle(method, args, identity))
    result = attempt()
    if mode == "before":
        assert result["status"] == "refused" and not uploads and not service.client.calls
        return
    assert result["status"] == "in_doubt" and "private detail" not in result.get("reason", "")
    if mode == "login":
        assert service.state == "login_required"
        service.state = "ready"
    assert attempt()["status"] == "in_doubt"
    assert len(uploads) == 1 and len(service.client.calls) == int(mode == "outbox")


@pytest.mark.parametrize("stage", ["before", "response", "mark", "note", "accepted"])
@pytest.mark.parametrize("error", [ValueError, KeyError, TypeError])
def test_ninth_text_admission_and_receipt(pump, monkeypatch, stage, error):
    import owner_telegram_rpc as rpc
    method, args = "yegor_send", dict(chat="42", text="synthetic")
    manager, execution, service = _seventh_client(None, method, args)
    def attempt():
        with rpc.authorize(manager, execution, method, args, args) as identity:
            return asyncio.run(service.handle(method, args, identity))
    def fail(*a, **kw):
        raise error("private detail")
    if stage == "accepted":
        assert attempt()["status"] == "ok"
    with monkeypatch.context() as m:
        if stage == "before":
            m.setattr(service, "_check_destination", fail)
        elif stage == "response":
            original = type(service.client).__call__
            async def uncertain(*a, **kw):
                await original(*a, **kw)
                fail()
            m.setattr(type(service.client), "__call__", uncertain)
        elif stage == "mark":
            m.setattr(service.outbox, "mark_accepted", fail)
        else:
            m.setattr(service.wakes, "note_sent", fail)
        result = attempt()
    if stage == "before":
        assert result["status"] == "refused" and not service.client.calls
    else:
        assert result["status"] == "in_doubt" and "private detail" not in result["reason"]
        assert len(service.client.calls) == 1
    assert attempt()["status"] == ("in_doubt" if stage in ("response", "mark") else "ok")
    assert len(service.client.calls) == 1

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


@pytest.mark.parametrize("kind", [ValueError, RuntimeError])
def test_eleventh_raw_accepted_then_error(pump, monkeypatch, kind):
    import owner_telegram_rpc as rpc
    method = "yegor_mtproto"
    args = dict(action="call", request="functions.messages.SendMessageRequest",
                params={"peer":"me", "message":"synthetic"})
    manager, execution, service = _seventh_client(None, method, args)
    def failed(*args):
        raise kind("local receipt failed")
    monkeypatch.setattr(service.wakes, "note_sent", failed)
    with rpc.authorize(manager, execution, method, args, args) as identity:
        result = asyncio.run(service.handle(method, args, identity))
    assert len(service.client.calls) == 1, result
    assert result["status"] == "in_doubt", result
    with rpc.authorize(manager, execution, method, args, args) as again:
        replay = asyncio.run(service.handle(method, args, again))
    assert replay["status"] == "in_doubt"
    assert len(service.client.calls) == 1


@pytest.mark.parametrize("mode", ["suppressed", "new", "sent", "transfer", "explicit"])
def test_eleventh_shared_notice(pump, mode):
    ledger, ids = _sixth_threads()
    ledger.observe_incoming(peer_id=7, sender_id=7, message_id=51, text="A",
                            received_at=51, sender_is_owner=mode == "explicit")
    def pending():
        return [i["id"] for i in ledger.pending_notifications()]
    if mode == "explicit":
        # An explicit authored override of silence on her owner's response
        # is an existing contract. Automatic notification must remain silent.
        assert not pending()
        ledger.set_notice(ids[0], True)
        assert pending() == [ids[0]]
        ledger.set_notice(ids[1], True)
        assert pending() == [ids[0]]
        return
    assert pending() == [ids[1]]
    if mode == "sent":
        assert ledger.mark_notified(ids[1])
    if mode == "transfer":
        ledger.set_notice(ids[1], False)
    target = ids[2] if mode == "new" else ids[0]
    ledger.set_notice(target, True)
    assert pending() == ([] if mode == "sent" else [target if mode == "transfer" else ids[1]])


def test_eleventh_raw_reply_serialization(pump, monkeypatch):
    import owner_telegram_rpc as rpc
    method = "yegor_mtproto"
    args = dict(action="call", request="functions.messages.SendMessageRequest",
                params={"peer":"me", "message":"synthetic"})
    manager, execution, service = _seventh_client(None, method, args)
    handle = service.dispatcher.handle
    async def lose(*a, **kw):
        reply = await handle(*a, **kw)
        assert reply["receipt"]["status"] == "ok"
        raise ValueError("local response lost")
    monkeypatch.setattr(service.dispatcher, "handle", lose)
    with rpc.authorize(manager, execution, method, args, args) as identity:
        result = asyncio.run(service.handle(method, args, identity))
    assert len(service.client.calls) == 1
    assert result["status"] == "in_doubt", result

@pytest.mark.parametrize("mode", ["edit", "edit_event", "restart", "uncertain", "before", "delete"])
def test_twelfth_one_automatic_notice(pump, monkeypatch, mode):
    ledger, ids = _sixth_threads()
    ledger.observe_incoming(peer_id=7, sender_id=7, sender_name="Alice", message_id=51, text="A", received_at=51)
    deliveries = runner.owner_delivery.OwnerDeliveryLedger(agent.BASE/"owner/events.jsonl")
    monkeypatch.setattr(runner.owner_delivery, "LEDGER", deliveries)
    monkeypatch.setattr(runner.telegram_followups, "LEDGER", ledger)
    monkeypatch.setattr(runner, "_owner_dm", lambda: (42, ""))
    monkeypatch.setattr(runner, "OWNER_ID", 42)
    sent = []
    async def send(chat, text, *, before_send, **kwargs):
        if mode == "before" and not sent:
            _sixth_change(ledger, False)
        await before_send()
        sent.append(text.splitlines()[-1])
        if len(sent) == 1 and mode != "before":
            _sixth_change(ledger, mode == "delete")
            if mode in ("edit_event", "delete"):
                await runner._supersede_pending_followup_deliveries(ids[1], reason="response_changed")
            if mode == "uncertain":
                raise OSError("reply lost")
        return type("Message", (), {"id": 52})(), 1
    monkeypatch.setattr(runner, "_send_message_idempotent", send)
    if mode == "restart":
        def fail(*a, **kw):
            raise OSError("crash before mark")
        monkeypatch.setattr(ledger, "mark_notified", fail)
    if mode in ("restart", "uncertain"):
        with pytest.raises(OSError):
            asyncio.run(runner._followups_once())
    else:
        asyncio.run(runner._followups_once())
    ledger = type(ledger)(ledger.path)
    monkeypatch.setattr(runner.telegram_followups, "LEDGER", ledger)
    for _ in range(2):
        asyncio.run(runner._owner_deliveries_once())
        asyncio.run(runner._followups_once())
    assert sent == (["B"] if mode == "before" else ["A"])
    row = ledger.get(ids[1])
    assert row["response"]["text"] == ("" if mode == "delete" else "B")
    if mode == "uncertain":
        assert not row.get("notified_at") and row.get("notice_attempt")
    else:
        assert row["notified_at"]
        if mode != "before":
            assert row["notified_source"] == "51"
        assert not ledger.pending_notifications()
    ledger.set_notice(ids[0], True)
    asyncio.run(runner._followups_once())
    assert len(sent) == 1


def test_thirteenth_notice_limit_is_visible_in_the_live_rail(monkeypatch):
    import rails
    from pathlib import Path
    monkeypatch.delenv("PRAXIS_LINKED_WORK", raising=False)
    monkeypatch.setattr(rails, "_SRC_CACHE", {})
    monkeypatch.setattr(rails, "_CODE_ONLY_CACHE", {})
    assert (rails.CODE_DIR / "mtproto_runner.py").resolve() == Path(runner.__file__).resolve()
    assert "за тик не больше 10 писем" in rails._followup_caps()


def test_thirteenth_recovery_does_not_use_the_new_notice_budget(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.delenv("PRAXIS_LINKED_WORK", raising=False)
    monkeypatch.delenv("PRAXIS_WORK_OVERVIEW", raising=False)
    monkeypatch.setattr(runner, "OWNER_ID", 42)
    new = [dict(id=str(i), response=dict(text=str(i), message_id=i+1)) for i in range(12)]
    before = dict(id="old-A", notice_attempt={"delivery_id": "a"})
    after = dict(id="old-B", notice_attempt={"delivery_id": "b"})
    def snapshot(*, include_attempts):
        assert include_attempts
        return [before, *new, after]
    recovered, sent = [], []
    async def confirm(fid, delivery):
        recovered.append((fid, delivery["id"]))
    async def deliver(row):
        sent.append(row["correlation"]["followup_id"])
        return {"status": "pending"}
    monkeypatch.setattr(runner.telegram_followups, "LEDGER", SimpleNamespace(pending_notifications=snapshot))
    monkeypatch.setattr(runner.owner_delivery, "LEDGER", SimpleNamespace(
        get=lambda key: {"id": key}, emit=lambda kind, **row: row))
    monkeypatch.setattr(runner, "_confirm_followup", confirm)
    monkeypatch.setattr(runner, "_deliver_owner_item", deliver)
    asyncio.run(runner._followups_once())
    assert recovered == [("old-A", "a"), ("old-B", "b")]
    assert sent == [str(i) for i in range(10)]


# Offline boundary cases from the independent R13 review, adapted to the original tree.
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


def test_fourteenth_pause_over_transport_pause(pump, monkeypatch):
    box, entry = _pending_narration(monkeypatch)
    rid = entry['run_id']
    manager = agent._runs()
    manager.transition(rid, 'paused', expected='running',
                       reason='durable narrate intent awaits Telegram acceptance',
                       details=dict(call_id=entry['call_id'], idempotency_key=entry['key']))
    assert agent.direct_outbox_prepared(entry)
    manager.request_pause(rid, actor='owner', reason='do not send')
    manager = run_manager.RunManager(agent.BASE)
    assert manager.manifest(rid)['control']['action'] == 'pause'
    with pytest.raises(work.Conflict):
        work_return.before_outbox(agent.BASE, manager.context(rid), manager,
                          dict(tool='narrate', call_id=entry['call_id'], key=entry['key']))
    assert box.get(entry['key'])['state'] == 'pending'


def _boundary_ledgers(monkeypatch):
    ledger = runner.telegram_followups.FollowUpLedger(agent.BASE/'followups.json')
    deliveries = runner.owner_delivery.OwnerDeliveryLedger(agent.BASE/'owner/events.jsonl')
    monkeypatch.setattr(runner.owner_delivery, 'LEDGER', deliveries)
    monkeypatch.setattr(runner.telegram_followups, 'LEDGER', ledger)
    monkeypatch.setattr(runner, '_owner_dm', lambda: (42, ''))
    monkeypatch.setattr(runner, 'OWNER_ID', 42)
    monkeypatch.delenv('PRAXIS_LINKED_WORK', raising=False)
    monkeypatch.delenv('PRAXIS_WORK_OVERVIEW', raising=False)
    return ledger, deliveries


def _boundary_answer(ledger, peer):
    row = ledger.create(target_ref=str(peer), target_label='Guest', target_peer_id=peer,
                        target_user_id=peer, sent_message_id=50, request_text='notice',
                        notify_owner=True, notice_source='owner', sent_at=1)
    ledger.observe_incoming(peer_id=peer, sender_id=peer, sender_name='Guest',
                            message_id=51, reply_to_message_id=50, text='A', received_at=2)
    return row['id']


def test_fourteenth_rearm_after_no_send(pump, monkeypatch):
    ledger, deliveries = _boundary_ledgers(monkeypatch)
    from types import SimpleNamespace
    tid = _boundary_answer(ledger, 71)
    attempts, sent = [], []
    async def transport(chat, body, *, before_send, delivery_key, **kw):
        attempts.append(delivery_key)
        if len(attempts) == 1:
            ledger.set_notice(tid, False)
        await before_send()
        sent.append(body)
        return SimpleNamespace(id=54), 1
    monkeypatch.setattr(runner, '_send_message_idempotent', transport)
    asyncio.run(runner._followups_once())
    assert not sent and deliveries.list(include_superseded=True)[0]['status'] == 'superseded'
    ledger.set_notice(tid, True)
    ledger.set_notice(tid, True)
    ledger, deliveries = _boundary_ledgers(monkeypatch)
    for _ in range(2):
        asyncio.run(runner._followups_once())
    assert len(set(attempts)) == 2 and len(sent) == 1 and ledger.get(tid)['notified_source'] == '51'
    assert ledger.get(tid)['notice_epoch'] == 1


def test_fourteenth_uncertain_prefix_does_not_hide_unrelated_delivery(pump, monkeypatch):
    from types import SimpleNamespace
    ledger, deliveries = _boundary_ledgers(monkeypatch)
    calls = []
    async def transport(chat, body, *, before_send, delivery_key, **kw):
        await before_send()
        calls.append(delivery_key)
        if len(calls) <= 10:
            raise OSError('lost receipt')
        return SimpleNamespace(id=55), 1
    monkeypatch.setattr(runner, '_send_message_idempotent', transport)
    for peer in range(100, 110):
        _boundary_answer(ledger, peer)
        with pytest.raises(OSError):
            asyncio.run(runner._followups_once())
    ledger, deliveries = _boundary_ledgers(monkeypatch)
    alert = deliveries.emit('run_result', title='unrelated', outcome='success', dedupe_key='run:test')
    for _ in range(2):
        asyncio.run(runner._owner_deliveries_once())
    assert len(set(calls)) == len(calls) == 11
    assert deliveries.get(alert['id'])['status'] == 'delivered'
    pending = ledger.pending_notifications(include_attempts=True)
    assert len(pending) == 10
    for row in pending:
        ledger.set_notice(row['id'], False)
        ledger.set_notice(row['id'], True)
    asyncio.run(runner._owner_deliveries_once())
    asyncio.run(runner._followups_once())
    assert len(calls) == 11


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


@pytest.mark.parametrize("when", ["lookup", "upload", "lost", "normal"])
def test_fourteenth_media_admission_before_upload_and_send(pump, monkeypatch, when):
    from types import SimpleNamespace
    from telethon.tl import types
    import telegram_outbox
    box = telegram_outbox.TelegramOutbox(agent.BASE/"boundary", max_attempts=1)
    file = agent.BASE/"upload.txt"
    file.write_text("local fixture")
    entry = box.prepare_file(idempotency_key="fixture:upload", peer_id=42, run_id="fixture",
                             call_id="call", purpose="tool:send_file", source=file,
                             visible_filename=file.name, mime="text/plain", caption="test")
    calls = []
    class Client:
        async def get_input_entity(self, ref):
            calls.append("lookup")
            return types.InputPeerUser(42, 1)

        async def _file_to_media(self, *args, **kwargs):
            calls.append("upload")
            if when == "lost":
                raise asyncio.CancelledError
            return None, types.InputMediaEmpty(), None

        async def _parse_message_text(self, text, _):
            return text, []

        async def __call__(self, request):
            calls.append("send")
            return object()

        def _get_response_message(self, *_):
            return SimpleNamespace(id=53)

    monkeypatch.setattr(runner, "client", Client())
    monkeypatch.setattr(runner, "_DIRECT_OUTBOX", box)
    monkeypatch.setattr(runner, "_DIRECT_OUTBOX_RECOVERY", {})
    monkeypatch.setattr(runner, "_run_cancel_requested", lambda *_: when in calls)
    monkeypatch.setattr(runner, "_frozen_refusal", lambda *_: "")
    monkeypatch.setattr(runner.addressed_replies, "record_outbox", lambda *a: None)
    monkeypatch.setattr(agent, "direct_outbox_prepared", lambda *a, **k: True)
    if when == "lost":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(runner._send_direct_outbox_entry(entry, entity=42))
        assert runner._DIRECT_OUTBOX_RECOVERY[entry["key"]][2] == runner._DIRECT_OUTBOX_UNKNOWN_RECOVERY
    elif when in ("lookup", "upload"):
        with pytest.raises(runner._DirectOutboxCancelPending):
            asyncio.run(runner._send_direct_outbox_entry(entry, entity=42))
        assert box.get(entry["key"])["state"] == "pending"
    else:
        asyncio.run(runner._send_direct_outbox_entry(entry, entity=42))
    assert calls == ["lookup", "upload", "send"][:{"lookup":1, "upload":2, "lost":2, "normal":3}[when]]


def test_fourteenth_explicit_pause_at_second_read_of_attempt(pump, monkeypatch):
    from telethon.tl import types
    box, entry = _pending_narration(monkeypatch)
    rid = entry["run_id"]
    manager = agent._runs()
    manager.transition(rid, "paused", expected="running",
                       reason="durable narrate intent awaits Telegram acceptance",
                       details=dict(call_id=entry["call_id"], idempotency_key=entry["key"]))
    assert agent.direct_outbox_prepared(entry)
    reads, sent = [], []
    class Client:
        async def get_input_entity(self, ref):
            return types.InputPeerUser(42, 1)

        async def _parse_message_text(self, text, _):
            return text, []

        async def __call__(self, request):
            sent.append(request.peer)
            raise AssertionError("message crossed owner pause")

    journal = runner._journal_row
    async def read(key):
        row = await journal(key)
        if row and row["state"] == "in_flight":
            reads.append(row["attempt_event_id"])
            if len(reads) == 2:
                manager.request_pause(rid, actor="owner", reason="pause this run")
        return row
    monkeypatch.setattr(runner, "_journal_row", read)
    monkeypatch.setattr(runner, "client", Client())
    with pytest.raises(agent.DurableSideEffectPending):
        asyncio.run(runner._send_direct_outbox_entry(entry, entity=42))
    assert not sent and len(reads) == 2 and len(set(reads)) == 1
    state = box.get(entry["key"])
    assert state["state"] == "pending" and state["attempts"] == 0


def test_fourteenth_old_admission_cannot_claim_rearmed_notice(pump, monkeypatch):
    ledger, _ = _boundary_ledgers(monkeypatch)
    tid = _boundary_answer(ledger, 85)
    ledger.set_notice(tid, False)
    ledger.set_notice(tid, True)
    assert not ledger.begin_notice(tid, 'old', '51')
    assert ledger.begin_notice(tid, 'new', '51', epoch=1)
    assert ledger.get(tid)['notice_attempt']['delivery_id'] == 'new'
