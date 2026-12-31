"""Exercise the same worker across publication, render, subsequent turns and recovery."""
import json

import pytest

import agent
import forge
import run_manager
import work_lifecycle as work
import work_receipts as receipts
import work_return as wr
from core import events, subagents
from test_work_continuation_1912 import (_Model, _arrives, _await_in_run, _card, _inputs,
                                         _say, _status, _supplements_in, _tool)
from test_work_pump_1612 import OTHER, ROOT, _initial_profile, _pending, _publish, _root, _tick, _write, pump


class Worker:
    uid = "agent-00abc202"

    def __init__(self, target, *, preview=False):
        self.target = target
        self.unit = forge.TASKS_DIR / target / "agents" / self.uid
        self.request = dict(task_id=target, id=self.uid, role="worker",
                            created="2026-12-16T00:01:00Z", root="/offline")
        self.result = dict(status="done", finished="2026-12-16T00:02:00Z", role="worker",
                           reported_inline=False, generation="2" * 32,
                           result="FINAL-B" + ("ю" * 21000 if preview else ""))
        self.assignment = _write(self.unit / "request.json", self.request)
        self.start = receipts.lookup(agent.BASE, target, self.uid)
        assert self.start["verified"]

    def commit(self, mode="clean"):
        if mode == "reassigned":
            self.request["brief"] = "different assignment"
            self.assignment = _write(self.unit / "request.json", self.request)
        self.sha = _write(self.unit / "result.json", self.result)
        (self.unit / "supervisor.log").write_text("END-OF-JOURNAL-B")
        if mode == "incomplete":
            return
        _write(self.unit / "checkpoint.json", dict(next_boundary="settled", task_id=self.target,
               unit_id=self.uid, generation=self.result["generation"],
               request_sha256=self.assignment, result_sha256=self.sha))
        self.fact = receipts.recover(agent.BASE, self.target, self.uid)
        assert self.fact["terminal"] and self.fact["result_sha"] == self.sha
        assert receipts.matches_target(self.start, self.fact) == (mode != "reassigned")

    def publish(self):
        self.commit()
        payload = subagents.normalize(self.target, self.uid, self.result, self.request, result_sha256=self.sha)
        self.event = events.emit("subagent_result", "forge", payload,
                                 dedup_key=subagents.event_key(self.target, self.uid))
        assert receipts.resolve(agent.BASE, self.event)["key"] == self.fact["key"]

    def poll(self, call="read-b"):
        return _tool("coding_agent", call, action="poll", task_id=self.target, agent_id=self.uid)


def _prepare(monkeypatch, target):
    for name in ("PRAXIS_WORK_LOOP", "PRAXIS_CHAT_REPLY_HAND", "PRAXIS_TOOLS_POINTERS"):
        monkeypatch.setenv(name, "off")
    if target == OTHER:
        _root(OTHER, linked=True)
        work.materialize(agent.BASE, OTHER)
    _publish(ROOT, 96700, awaited=True)


def _reopen(monkeypatch, model):
    manager = run_manager.RunManager(agent.BASE)
    monkeypatch.setattr(agent, "_RUN_MANAGER", manager)
    monkeypatch.setattr(wr, "_SUPPLIED", {})
    manager.recover(run_ids=[model.requests[0]["run_id"]])
    _tick()
    _tick()
    return manager


def _later(m):
    return _say("Reviewed.")


def _lost(m):
    raise TimeoutError("input accepted, answer unavailable")


@pytest.mark.parametrize("target", [ROOT, OTHER])
@pytest.mark.parametrize("mode", ["incomplete", "reassigned", "removed", "replaced", "already-ready",
                                  "split-commit", "split-remove", "running"])
def test_worker_version_during_render(pump, monkeypatch, target, mode):
    _prepare(monkeypatch, target)
    worker = Worker(target)
    real = forge.agent
    rendered = []
    read_log = forge._tail

    def between_reads(path, *args, **kwargs):
        # Forge samples the state before it opens the body. Interleave a write
        # or a removal between those two real reads, without editing the view.
        if path == worker.unit / "supervisor.log" and not rendered:
            if mode == "split-commit":
                worker.commit()
            elif mode == "split-remove":
                (worker.unit / "result.json").unlink()
        return read_log(path, *args, **kwargs)

    monkeypatch.setattr(forge, "_tail", between_reads)

    def render(tid, **kw):
        if kw.get("agent_id") != worker.uid:
            return real(tid, **kw)
        if mode not in ("already-ready", "running", "split-commit"):
            worker.commit(mode)
        view = real(tid, **kw)
        rendered.append(view)
        if mode == "removed":
            (worker.unit / "result.json").unlink()
        if mode in ("replaced", "already-ready"):
            worker.result.update(result="CHANGED-B")
            worker.commit()
        if mode == "running":
            worker.commit()  # The read finished *before* publication.
        return view

    def first(m):
        if mode == "already-ready":
            worker.commit()
        return worker.poll()

    monkeypatch.setattr(forge, "agent", render)
    model = _Model(first, _later)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    view, = rendered
    sent = [s for req in model.requests for s in wr._tool_blocks(req["messages"], "read-b")]
    if mode == "running":
        assert len(model.requests) == 2 and view in sent[0]
        assert json.loads(view.split("\n--- worker log ---\n")[0])["result_sha256"] == ""
    else:
        assert "FINAL-B" in view and "END-OF-JOURNAL-B" in view
        if mode.startswith("split-"):
            parsed = json.loads(view.split("\n--- worker log ---\n")[0])
            assert (parsed["result_sha256"] == "") == (mode == "split-remove")
            assert (parsed["status"] == "done") == (mode == "split-remove")
        assert not any(t in str(model.requests) for t in ("FINAL-B", "END-OF-JOURNAL-B", "CHANGED-B"))
    assert not any(i["polls"] for i in work.read(agent.BASE, target)["results"].values())


@pytest.mark.parametrize('first_loss', [True, False])
def test_foreign_review_preview_interrupted_history(pump, monkeypatch, first_loss):
    from test_work_five_returns import pending_review, evidence
    _prepare(monkeypatch, OTHER)
    monkeypatch.setattr(agent.context_policy, 'inline_chars', lambda: 4000)
    def first(m):
        assert pending_review('insufficient', dict(path='candidate/code.py', reason='x'*2300), target=OTHER)()
        return _tool('coding_review', 'read-b', action='status', task_id=OTHER, review_id=evidence.RID)
    model = _Model(first, _lost if first_loss else lambda m: _status('after-b'), _lost, _later)
    monkeypatch.setattr(agent.llm, 'chat', model)
    _tick()
    assert len(model.requests) == (2 if first_loss else 3)
    block, = wr._tool_blocks(model.requests[1]['messages'], 'read-b')
    assert 'review_leads' in block and 'x'*2300 not in block
    manager = _reopen(monkeypatch, model)
    row = work.read(agent.BASE, OTHER)
    item, = row['results'].values()
    assert not wr._poll_proof(manager, item['polls'][0], fact=item['fact'])
    assert bool(row.get('reconciliation')) is first_loss


@pytest.mark.parametrize("profile", [False, True])
@pytest.mark.parametrize("target,wait", [(ROOT, True), (ROOT, False), (OTHER, False)])
@pytest.mark.parametrize("loss", ["first", "history", "new-read", "new-result"])
def test_late_preview_and_interrupted_history(pump, monkeypatch, profile, target, wait, loss):
    _prepare(monkeypatch, target)
    if profile:
        _initial_profile(monkeypatch)
    b = Worker(target, preview=True)
    real = forge.agent
    rendered = []

    def render(tid, **kw):
        if kw.get("agent_id") != b.uid:
            return real(tid, **kw)
        if not rendered:
            b.publish()
        rendered.append(real(tid, **kw))
        return rendered[-1]

    def first(m):
        if wait:
            _await_in_run(b.start)
        return b.poll()

    def second(m):
        if loss == "new-result":
            _arrives(m, 96702)
        if loss == "new-read":
            return b.poll("another-b")
        return _status("after-b")

    monkeypatch.setattr(forge, "agent", render)
    model = _Model(first, _lost if loss == "first" else second, _lost, _later, _later)
    monkeypatch.setattr(agent.llm, "chat", model)
    _tick()
    assert len(rendered) == (2 if loss == "new-read" else 1)
    rid = model.requests[0]["run_id"]
    assert len(model.requests) == (2 if loss == "first" else 3)
    key = b.fact["key"]
    sent = model.requests[1]["messages"]
    value, = wr._tool_blocks(sent, "read-b")
    assert '"view_truncated": true' in value and "FINAL-B" not in value and b.sha in value
    assert (key in str(_supplements_in(sent))) == wait
    if loss != "first":
        assert model.requests[2]["messages"][:len(sent)] == sent
    manager = _reopen(monkeypatch, model)
    assert len(model.requests) == (2 if loss == "first" else 3)
    row = work.read(agent.BASE, target)
    item = row["results"][key]
    assert len(item["polls"]) == len(rendered) and all(p.get("preview_only") for p in item["polls"])
    assert all(wr._poll_proof(manager, p, fact=item["fact"]) is None for p in item["polls"])
    assert wr.presentation_valid(manager, row, key) == (wait and loss != "first")
    if wait and loss != "first":
        assert item["shown"]["call_id"] == _inputs(rid, manager)[1][0]["call_id"]
    if loss == "history":
        assert not row.get("reconciliation") and not _card()["claim"] and not _pending()
    elif loss == "new-result":
        c = model.late[0][1]["key"]
        assert c in _card()["reconciliation"]["keys"] and not _card()["results"][c]["shown"]
        if target == OTHER:
            assert not row.get("reconciliation")
    else:
        assert key in row["reconciliation"]["keys"]
        assert b.event["dedup_key"] in _pending()
