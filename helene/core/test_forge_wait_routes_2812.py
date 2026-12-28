"""A refused nested replacement cannot be a linked work's only exit route."""
import agent
import pytest
import work_exit
import work_lifecycle as life
import work_receipts as receipts
from test_linked_decisions_2812 import linked, _unit, _wait, _choice, UID
from test_work_pump_1612 import ROOT, _write, pump


def test_parked_ancestor_loses_only_the_selected_refused_route(linked, monkeypatch):
    monkeypatch.setattr(agent, 'linked_report_available', lambda: True)
    parent, _ = _unit()
    target = _wait(linked)
    row = life.read(agent.BASE, ROOT)
    wait = row['waits'][target]
    child = parent.parent / 'agent-12345678'
    helper = parent.parent / 'agent-22222222'
    sibling = parent.parent / 'agent-33333333'
    for unit, owner in [(child, UID), (helper, child.name), (sibling, UID)]:
        _write(unit / 'request.json', dict(id=unit.name, parent_unit_id=owner, task_id=ROOT,
               root='/offline', role='scout', created='T0'))
    _write(parent/'handoff.json', dict(state='waiting', child_unit_id=child.name))
    _write(helper/'result.json', dict(status='done', finished='T1'))
    for unit in (child, sibling):
        _write(unit/'handoff.json', dict(state='returned', child_unit_id=helper.name,
               restart_requested=True, wait_launch_id='current'))
        _write(unit/'wait-restart-refused.json', dict(wait_launch_id='old' if unit == child else 'current'))
    assert work_exit.viable_wait(agent.BASE, wait)
    assert work_exit._route(agent.BASE, row)
    _write(child/'wait-restart-refused.json', dict(wait_launch_id='current'))
    assert not work_exit.viable_wait(agent.BASE, wait)
    assert not work_exit._route(agent.BASE, row)
    with pytest.raises(life.Conflict):
        _choice(linked, resume_on=target)
    assert life.read(agent.BASE, ROOT) == row
    assert not receipts.recover(agent.BASE, ROOT, UID)['terminal']
    assert not receipts.recover(agent.BASE, ROOT, child.name)['terminal']
    sha = _write(child/'result.json', dict(status='stopped', finished='T2'))
    _write(child/'stop.json', dict(state='settled', result_sha256=sha))
    assert work_exit._route(agent.BASE, row)  # parent can now receive the selected cancellation
    _write(parent/'handoff.json', dict(state='waiting', child_unit_id=helper.name))
    assert not work_exit._route(agent.BASE, row)  # a grandchild isn't the root's immediate selection
