"""End-to-end desktop handoff on an isolated journal, with a simulated model."""
from types import SimpleNamespace

from test_work_pump_1612 import (pump, _publish, _pending, _root, ROOT, OTHER, LEGACY,
                                 tasks, work_store, work, agent, events, forge, work_return)


def test_window_handling_preserves_selected_and_delivers_independent_results(pump, monkeypatch):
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
    runner = ForgeEvents(continuity, events, forge, SimpleNamespace(value=lambda _: 0))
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
    row = work.read(base, ROOT)
    assert row["results"][receipt["key"]]["settled"] == rid
    assert row["results"][muted["key"]]["muted"] and not row["claim"]
