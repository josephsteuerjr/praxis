"""Cross-check the six review boundaries using real artifacts and a local model."""
import json
import types

import pytest

import agent
import forge
import keat_live
import run_resume
import work_return as wr
from core import events
from test_work_continuation_1912 import (_Model, _arrives, _card, _inputs, _opening, _say,
                                         _supplements_in, _tool, _write_card)
from test_work_continuation_receipts_2012 import REAL_VOICE
from test_work_pump_1612 import ROOT, _pending, _publish, _tick, pump


def _journal(rid):
    return list(agent._runs().iter_events(rid, strict=True))


def _poll_text(messages):
    return [block["content"] for m in messages if m["role"] == "user" and isinstance(m["content"], list)
            for block in m["content"] if block.get("type") == "tool_result" and block.get("tool_use_id") == "poll"]


def test_only_the_inert_hand_may_resume(pump, monkeypatch):
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "on")
    monkeypatch.setenv("PRAXIS_WORK_DOD", "on")
    _publish(ROOT, 9010, awaited=True)
    model = _Model(lambda m: _tool("task_control", "missing", action="done"),
                   lambda m: _tool("task_control", "valid", action="done", evidence="Checked 9010"))
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    _tick()
    assert len(model.requests) == 2 and not _pending() and not _card()["claim"]
    journal = _journal(model.requests[0]["run_id"])
    first, second = [e for e in journal if e["kind"] == "tool_result"]
    assert first["call_id"] == "missing" and second["call_id"] == "valid"
    metadata = first["metadata"]
    assert run_resume._inert_closing_refusal(metadata)
    assert second["metadata"]["outcome"] == "ok" and not run_resume._inert_closing_refusal(second["metadata"])
    for mutation in (dict(operations=[["mkdir", "existing"]]), dict(operations=[["write", "TASK.md"]]),
                     dict(operations_cut=1), dict(target="held"), dict(outbound=[{}]),
                     dict(pending_hand=["pending"]), dict(outcome="in_doubt")):
        assert not run_resume._inert_closing_refusal(dict(metadata, **mutation))


@pytest.mark.parametrize("damage", ["clean", "path", "size", "line_count", "suffix", "wrong-id",
                                    "long-clean", "long-id", "long-lost-body", "long-sub-id"])
def test_actual_projection_before_transport(pump, monkeypatch, damage):
    monkeypatch.setenv("PRAXIS_CHAT_REPLY_HAND", "off")
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "off")
    _publish(ROOT, 9020, awaited=True)
    long = damage.startswith("long-")
    if damage == "long-lost-body":
        monkeypatch.setattr(agent.context_policy, "inline_chars", lambda: 320)

    def opening(m):
        if damage == "long-sub-id":
            b = _arrives(m, 9021)
        else:
            evt, b = _publish(ROOT, 9021)
            m.late.append((evt, b))
        if long:
            log = forge.TASKS_DIR / ROOT / "agents" / b["agent_id"] / "supervisor.log"
            log.write_text("trace 123\n" * 820)
        return _tool("coding_agent", "poll", action="poll", task_id=ROOT, agent_id=b["agent_id"])

    original = agent._result_for_model
    rendered = []

    def render(ref):
        text = original(ref)
        if ref.get("call_id") != "poll":
            return text
        assert ref["inline"]["truncated"] is long
        if damage in ("path", "size", "line_count"):
            text = original(dict(ref, **{damage: "other" if damage == "path" else ref[damage] + 1}))
        if damage.endswith("-id"):
            text = original(dict(ref, result_id="result-9999"))
        if damage == "suffix":
            text += "\n[another block]"
        rendered.append(text)
        return text

    model = _Model(opening, lambda m: _say("Read."))
    monkeypatch.setattr(agent, "_result_for_model", render)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    rid = model.requests[0]["run_id"]
    manager = agent._runs()
    key = model.late[0][1]["key"]
    request, data = _inputs(rid)[1]
    assert _poll_text(data["messages"]) == rendered and len(rendered) == 1
    sent = [e["kind"] for e in _journal(rid) if e.get("call_id") == request["call_id"]]
    if damage in ("clean", "long-clean"):
        assert len(model.requests) == 2 and "model_output" in sent
        assert _poll_text(model.requests[1]["messages"]) == rendered
        assert not _supplements_in(data["messages"])
        _tick()
        assert wr.presentation_valid(manager, _card(), key)
        assert _card()["results"][key]["settled"] == rid and not _pending()
    else:
        assert len(model.requests) == 1 and "model_output" not in sent
        assert any(e.get("linked_not_dispatched") and e.get("call_id") == request["call_id"]
                   for e in _journal(rid))
        item = _card()["results"][key]
        assert not item.get("shown") and not item.get("settled")
        assert not wr._poll_proof(manager, item["polls"][0], fact=item["fact"])


@pytest.mark.parametrize("defect", ["clean", "reorder", "event", "wake", "wrong-version", "duplicate"])
def test_archived_claim_rechecked_at_ack(pump, monkeypatch, defect):
    _publish(ROOT, 9040, awaited=True)
    _publish(ROOT, 9041, awaited=True)
    model = _Model(lambda m: _say("Both results read."))
    monkeypatch.setattr(agent.llm, "chat", model)
    with monkeypatch.context() as delay:
        delay.setattr(events, "mark_forge_publications", lambda *a, **kw: False)
        _tick()
    row = _card()
    rid = model.requests[0]["run_id"]
    claim = wr._presenting_claim(row, rid)
    keys = list(claim["keys"])
    assert len(keys) == len(_pending()) == 2 and not row["claim"]
    assert all(wr.presentation_valid(agent._runs(), row, k) for k in keys)
    if defect == "reorder":
        for name in ("keys", "presented", "wakes", "events"):
            claim[name].reverse()
    if defect == "event":
        claim["events"][1]["payload"]["work_result"] = keys[0]
    if defect == "wake":
        claim["wakes"].reverse()
    if defect == "wrong-version":
        claim["version"] += 1
    if defect == "duplicate":
        claim["keys"][1] = keys[0]
    if defect != "clean":
        _write_card(row)
    _tick()
    _tick()
    assert len(model.requests) == 1
    assert all(wr.presentation_valid(agent._runs(), _card(), k) == (defect == "clean") for k in keys)
    assert len(_pending()) == (0 if defect == "clean" else 2)


@pytest.mark.parametrize("mode", ["clean", "reason", "messages", "after-output"])
def test_actual_keat_revocation_and_conflicts(pump, monkeypatch, tmp_path, mode):
    policy = tmp_path / "receipt-policy.json"
    policy.write_text(json.dumps(dict(schema="keat.capture-policy.v1", namespace="test",
        root=str(tmp_path), enrollments=[dict(stream="1", mode="owner", capture=dict(
            issuer="explicit-admin", policy_revision="p1", audience=["owner"],
            transfer="none", presence_hidden=False))])))
    for var, val in (("CAPTURE", "on"), ("CAPTURE_POLICY", str(policy)), ("MODES", "owner"),
                     ("STREAMS", "1")):
        monkeypatch.setenv("PRAXIS_KEAT_" + var, val)
    monkeypatch.setenv("PRAXIS_KEAT", "serve")

    def voice(seed, history, *args, **kwargs):
        state = keat_live.capture_turn(types.SimpleNamespace(chat_id=1, is_dm=True, owner=True), seed, history)
        assert state is not None
        token = agent._KEAT_CAPTURE_STATE.set(state)
        try:
            return REAL_VOICE(seed, history, *args, **kwargs)
        finally:
            agent._KEAT_CAPTURE_STATE.reset(token)

    _, a = _publish(ROOT, 9050, awaited=True)
    model = _Model(_opening(9051), lambda m: _say("Read."))
    manager = agent._runs()
    save = manager.store_result

    def persist(rid, data, **kw):
        if kw.get("event_kind") == "model_input_fallback" and mode in ("reason", "messages"):
            value = json.loads(data)
            if mode == "reason":
                value["reason"] = "other"
            else:
                value["messages"].append({"role": "user", "content": "unrelated"})
            data = json.dumps(value)
        return save(rid, data, **kw)

    monkeypatch.setattr(agent, "_voice", voice)
    monkeypatch.setattr(keat_live, "finalize_provider_receipt", lambda *a, **kw: False)
    monkeypatch.setattr(agent.llm, "chat", model)
    monkeypatch.setattr(manager, "store_result", persist)
    with monkeypatch.context() as delay:
        delay.setattr(events, "mark_forge_publications", lambda *a, **kw: False)
        _tick()
    row = _card()
    item = row["results"][a["key"]]
    rid = (item["shown"] or row["claim"])["run_id"]
    journal = _journal(rid)
    fallbacks = [e for e in journal if e["kind"] == "model_input_fallback"]
    assert fallbacks
    if mode in ("reason", "messages"):
        assert not model.requests and not item["shown"] and _pending()
        assert any(e.get("linked_not_dispatched") for e in journal)
        return
    assert len(fallbacks) == len(model.requests) == 2
    for step, key in enumerate([a["key"], model.late[0][1]["key"]]):
        actual = wr._artifact(manager._find(rid), fallbacks[step])
        assert actual["messages"] == model.requests[step]["messages"]
        assert row["results"][key]["shown"]["sha256"] == fallbacks[step]["result"]["sha256"]
        assert wr.presentation_valid(manager, row, key)
    if mode == "after-output":
        cid = fallbacks[-1]["call_id"]
        manager.append_event(rid, "model_failed", call_id=cid, linked_not_dispatched=True)
        assert cid in wr._effective_started(_journal(rid))
        assert not wr.presentation_valid(manager, row, a["key"])
    _tick()
    assert len(model.requests) == 2 and len(_pending()) == (0 if mode == "clean" else 2)


@pytest.mark.parametrize("field,value", [
    ("event_seq", True), ("event_seq", 1.0), ("event_seq", "1"),
    ("seq", True), ("seq", 1.0), ("seq", "1"),
])
def test_journal_sequence_requires_plain_integer(field, value):
    # A one-event journal is where True can also impersonate the manifest cursor.
    row = dict(kind="run_created", run_id="r", seq=1)
    manifest = dict(event_seq=1)
    manager = types.SimpleNamespace(iter_events=lambda rid, strict: iter([row]))
    assert wr._complete_journal(manager, "r", manifest) == [row]
    (row if field == "seq" else manifest)[field] = value
    with pytest.raises(wr.work.Conflict, match="incomplete run journal"):
        wr._complete_journal(manager, "r", manifest)


@pytest.mark.parametrize("damage", ["boolean", "float", "later-float", "manifest-float"])
def test_journal_sequence_refuses_both_decisions_across_restart(pump, monkeypatch, damage):
    from unittest.mock import Mock

    import run_manager
    from test_work_lifecycle_1612 import bound, turn

    monkeypatch.setenv("PRAXIS_WORK_LOOP", "off")
    monkeypatch.setenv("HOME", str(agent.BASE))
    for number in (2711, 2712):
        _publish(ROOT, number, awaited=True)
    _tick()
    (rid, _, _), = pump
    manager = agent._runs()
    manager.use_verified_wals = True
    assert rid not in manager.live_run_ids()
    card = _card()
    keys = list(card["results"])
    assert len(keys) == 2 and not _pending()
    assert all(wr.presentation_valid(manager, card, k) for k in keys)

    path = manager.path(rid)
    wal, manifest = path / "events.jsonl", path / "manifest.json"
    if damage == "manifest-float":
        data = json.loads(manifest.read_bytes())
        data["event_seq"] = float(data["event_seq"])
        manifest.write_text(json.dumps(data), encoding="utf-8")
    else:
        lines = wal.read_bytes().splitlines(keepends=True)
        index = len(lines) // 2 if damage == "later-float" else 0
        row = json.loads(lines[index])
        assert row["seq"] == index + 1
        row["seq"] = True if damage == "boolean" else float(row["seq"])
        lines[index] = json.dumps(row).encode() + b"\n"
        wal.write_bytes(b"".join(lines))

    # Observe the real delivery boundaries as well as the durable delivery ledger.
    watched = []
    for module, name in ((events, "mark_forge_publications"), (events, "reserve_owner_transport"),
                         (agent, "forge_event_turn"), (agent, "run_delivery_started"), (wr, "before_outbox")):
        spy = Mock(wraps=getattr(module, name))
        monkeypatch.setattr(module, name, spy)
        watched.append(spy)
    files = (wal, manifest, events.DELIVERED, events.JOURNAL)
    snapshot = [p.read_bytes() for p in files]
    for attempt in range(2):
        if attempt:
            manager = run_manager.RunManager(agent.BASE)
            monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
        assert rid in manager.live_run_ids() and rid in manager.unsettled_run_ids()
        assert not any(wr.presentation_valid(manager, _card(), k) for k in keys)
        choice = dict(action="continue", reason="verified", revision=card["revision"],
                      next_move="inspect", results=keys)
        args = dict(action="work", task_id=ROOT, work=choice)
        with bound(turn(None), "coding_session", args, f"decision-{attempt}"):
            answer = agent.tool_coding_session(**args)
        assert "cannot verify original presentation" in answer
        assert not any(_card()["results"][k]["decision"] for k in keys)
        _tick()
        after = _card()
        assert not any(after["results"][k]["decision"] for k in keys)
        assert len(pump) == 1 and not _pending()
        assert [p.read_bytes() for p in files] == snapshot
        for spy in watched:
            spy.assert_not_called()
