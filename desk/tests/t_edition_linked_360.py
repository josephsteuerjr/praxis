"""End-to-end desktop handoff on an isolated journal, with a simulated model."""
from types import SimpleNamespace

import pytest

from test_work_pump_1612 import (pump, _publish, _pending, _root, ROOT, OTHER, LEGACY,
                                 tasks, work_store, work, agent, events, forge, work_return)


@pytest.fixture
def runner(pump, monkeypatch):
    import owner_stop
    monkeypatch.setattr(owner_stop, "_tree", agent.BASE)
    monkeypatch.setattr(owner_stop, "stopped", lambda: False)
    from localharness.continuity import Continuity
    from localharness.forge_events import ForgeEvents
    base = agent.BASE
    cfg = base / "fixture.json"
    cfg.write_text("{}", encoding="utf8")
    for target, attr in ((agent, "_create_durable_run"), (agent, "resume_durable_run"),
                         (agent._AgentResumeRuntime, "_validate_current_authority"),
                         (agent.run_snapshot, "write"), (agent._runs(), "create")):
        monkeypatch.setattr(target, attr, getattr(target, attr))
    monkeypatch.setattr(agent, "_helene_continuity", None, raising=False)
    continuity = Continuity(agent, SimpleNamespace(tree=base), cfg, lambda *_: None)
    continuity.install()
    return ForgeEvents(continuity, events, forge, SimpleNamespace(value=lambda _: 0))


def test_window_handling_preserves_selected_and_delivers_independent_results(pump, runner):
    legacy = _root(LEGACY)
    card = work_store.open_card(goal=legacy.goal, run_id=legacy.run_id, origin="praxis:self")
    held, _ = _publish(LEGACY, 1)
    alarm = tasks.add("wake", legacy.goal, work_id=card["id"],
                      after_forge=(LEGACY, held["payload"]["agent_id"]))
    linked, receipt = _publish(ROOT, 2, awaited=True)
    quiet, muted = _publish(ROOT, 3, quiet=True)
    plain, _ = _publish(OTHER, 4)
    for _ in range(3):
        runner.tick()
    assert _pending() == {held["dedup_key"]} and tasks.list_open() == [alarm]
    assert len(pump) == 2
    (rid, first, frame), (_, second, ordinary_frame) = pump
    assert first == (agent.forge_wake_key(linked),) and second == (agent.forge_wake_key(plain),)
    assert work_return.MARK in frame and receipt["key"] in frame
    assert work_return.MARK not in ordinary_frame
    row = work.read(agent.BASE, ROOT)
    assert row["results"][receipt["key"]]["settled"] == rid
    assert row["results"][muted["key"]]["muted"] and not row["claim"]


def test_review_hold_excludes_only_this_version_before_new_owner_wakes(pump, runner, monkeypatch):
    from localharness.forge_events import ForgeEvents, key
    rid, digest = "review-" + "1" * 16, "2" * 64
    payload = dict(schema="praxis.forge-review-result.v1", task_id=OTHER, review_id=rid,
                   subject_sha256="3"*64, outcome_sha256=digest, review_task_id="code-a1010101",
                   verdict="findings", status="observed", goal="fixture")
    logical = f"forge-review:{OTHER}:{rid}:{digest}"
    review = events.emit("forge_review_result", "forge_review", payload, dedup_key=logical)
    assert key(review).startswith("forge-review-version:")

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted

    runner.continuity.config_path.write_text('{"owner":{"name":"A"}}', encoding="utf8")
    with monkeypatch.context() as local:
        local.setattr(agent, "_voice", interrupt)
        with pytest.raises(Interrupted):
            runner.tick()
    runner.continuity.config_path.write_text('{"owner":{"name":"B"}}', encoding="utf8")
    restart = ForgeEvents(runner.continuity, events, forge, runner.perception)
    _root(LEGACY)
    fresh, _ = _publish(LEGACY, 5)
    for _ in range(3):
        restart.tick()
    assert key(review) in restart._held()[1]
    assert [step[1] for step in pump] == [(agent.forge_wake_key(fresh),)]
    assert _pending() == {logical}


def test_local_failure_does_not_exhaust_worker_delivery(pump, runner, monkeypatch):
    event, _ = _publish(OTHER, 12)

    def offline(*args, **kwargs):
        raise OSError("local frame unavailable")

    with monkeypatch.context() as local:
        local.setattr(agent, "_voice", offline)
        for _ in range(events.MAX_DELIVERY_ATTEMPTS + 1):
            with pytest.raises(agent.ForgeEventNotDispatched):
                runner.tick()
    assert _pending() == {event["dedup_key"]} and not pump
    runner.tick()
    runner.tick()
    assert [step[1] for step in pump] == [(agent.forge_wake_key(event),)]
    assert not _pending()


@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("profile", [False, True])
def test_direct_route_survives_offline_resume_without_reselecting_tools(
        pump, runner, monkeypatch, when, profile):
    from test_work_pump_1612 import _initial_profile
    from test_road_wait_0612 import APIConnectionError
    from localharness import owner_direct
    import run_patience
    import run_resume
    import copy
    monkeypatch.setenv("PRAXIS_CHAT_REPLY_HAND", "on")
    monkeypatch.setenv("PRAXIS_WORK_LOOP", "off")
    monkeypatch.setenv("PRAXIS_TOOLS_POINTERS", "off")
    if profile:
        _initial_profile(monkeypatch)
    sent, acknowledged, ids = [], [], []
    model, pause = agent.llm.chat, run_patience.road_wait_state

    def drain(current, messages):
        if acknowledged or (when == "during" and not sent):
            return [], lambda: None
        note = owner_direct.mark(dict(role="user", content="Fixture"),
                                 room="window", current=current, source="window")
        return [note], lambda: acknowledged.append(True)

    def provider(*args, **kwargs):
        sent.append(copy.deepcopy((kwargs["tools"], kwargs["messages"])))
        if "owner:window" in str(kwargs["messages"]) and len(sent) <= 2 + (when == "during"):
            raise APIConnectionError("temporary fixture")
        return model(*args, **kwargs)

    def immediate(*args, **kwargs):
        first, next_step, data = pause(*args, **kwargs)
        data["road_wait"]["not_before"] = "2000-01-01T00:00:00+00:00"
        return first, next_step, data

    monkeypatch.setattr(agent, "OWNER_INPUT_DRAIN", drain, raising=False)
    monkeypatch.setattr(agent.llm, "chat", provider)
    monkeypatch.setattr(run_patience, "road_wait_state", immediate)
    agent.task_window("Inspect fixture", mailbox_index="", on_run=ids.append)
    rid = ids[0]
    manager = agent._runs()
    for retry in range(2):
        assert manager.manifest(rid)["status"] == "paused"
        assert run_resume.plan_resume(manager, rid).auto_resume
        report = agent.resume_durable_run(rid)
        if retry == 0:
            assert report.get("run_status") == "paused"
    assert manager.manifest(rid)["status"] == "done"
    assert acknowledged == [True]
    assert len(sent) == 3 + (when == "during")
    assert sent[-3] == sent[-2] == sent[-1]
    assert sum(t.get("name") == "reply" for t in sent[-1][0]) == 1
    if when == "during":
        assert sent[0][0] == [t for t in sent[-1][0] if t.get("name") != "reply"]


def test_linked_window_respects_original_owner_after_restart(pump, runner):
    from test_work_pump_1612 import _write
    channel = agent.ChannelContext(owner=True, known=True, is_dm=True, chat_id="window", addressed=True)
    current = agent._create_durable_run(ctx=channel, kind="chat_turn", goal="inspect",
                                        conversation="fixture")
    choice = dict(action="accept", bounds="offline", next_move="read")
    args = dict(goal="inspect", success_criteria=["evidence"], action="start", work=choice)
    request = dict(tool="coding_session", args=args)
    intent = dict(request, model_request=request, run_id=current.run_id, call_id="accept")
    proof = work.accept(intent, current, channel, goal="inspect", criteria=["evidence"], choice=choice)
    task = dict(id=LEGACY, root="/offline", run_context={**current.to_dict(), "forge_task_id": LEGACY},
                goal="inspect", success_criteria=["evidence"])
    work.stamp(task, proof)
    _write(forge.TASKS_DIR / LEGACY / "task.json", task)
    assert agent._finish_durable_run(current.run_id, "done", final_text="ready", reason="end turn", strict=True)
    result, fact = _publish(LEGACY, 6, awaited=True)
    cfg = runner.continuity.config_path
    cfg.write_text('{"owner":{"name":"B"}}', encoding="utf8")
    runner.tick()
    assert not pump and result["dedup_key"] in _pending()
    cfg.write_text("{}", encoding="utf8")
    runner.tick()
    assert len(pump) == 1 and fact["key"] in pump[0][2] and not _pending()


@pytest.mark.parametrize("boundary", ["preview", "ack"])
def test_disabling_queue_retains_silent_and_loud_rows(pump, runner, monkeypatch, boundary):
    loud, _ = _publish(OTHER, 31)
    silent, _ = _publish(OTHER, 32, quiet=True)
    preview, commit = events.next_attempts_if, events.mark_delivered_if

    def disable_after_preview(*args):
        result = preview(*args)
        monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        return result

    def disable_before_ack(*args):
        monkeypatch.setenv("PRAXIS_FORGE_EVENTS", "off")
        return commit(*args)

    if boundary == "preview":
        monkeypatch.setattr(events, "next_attempts_if", disable_after_preview)
    else:
        monkeypatch.setattr(events, "mark_delivered_if", disable_before_ack)
    runner.tick()
    assert not pump and not events._load_delivered()
    assert _pending() == {loud["dedup_key"], silent["dedup_key"]}
