"""Bridge between durable swarm operations and Forge execution custody.

The logical owner can yield its slot while remaining the same journal writer.
No peer address confers process authority. Child results are observations until
Praxis records their disposition; accepted edges are rechecked on admission.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

import forge_swarm as swarm


def _index(plan):
    return {n['id']: n for n in plan.get('nodes', [])}


def _refresh(f, tid):
    return swarm.refresh(f._task_dir(tid), lambda aid: f._agent_snapshot(tid, aid))


def page(f, tid, node, *, offset=0, limit=8000, digest=''):
    """Only share a terminal answer, never a peer's private transcript or diff."""
    aid = node.get('agent_id')
    expected = digest or node.get('result_sha256')
    if not aid or not expected or expected != node.get('result_sha256'):
        raise ValueError('no current exact result for ' + node['id'])
    raw = (f._unit_dir(tid, 'agents', aid) / 'result.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('result revision changed: ' + node['id'])
    result = json.loads(raw)
    if result.get('status') not in f._TERMINAL_AGENT_STATES:
        raise ValueError('result not terminal')
    text = str(result.get('result') or result.get('error') or '')
    if type(offset) is not int or type(limit) is not int or not 0 <= offset <= len(text) or limit < 1:
        raise ValueError('invalid result range')
    end = min(offset + min(limit, 16000), len(text))
    return dict(node_id=node['id'], agent_id=aid, result_sha256=expected,
                status=result['status'], offset=offset, total_chars=len(text), text=text[offset:end],
                next_offset=end if end < len(text) else None)


def inputs(f, tid, node, nodes):
    deps = node.get('dependency_results') or {}
    return {dep: page(f, tid, nodes[dep], digest=sha, limit=max(1, 32000 // len(deps)))
            for dep, sha in deps.items()}


def _actor(f, tid, path, *, waiting=False):
    aid, req = f._worker_parent(tid, str(path) if path else '')
    task = f.get(tid) or {}
    if task.get('self_review') or task.get('source_update'):
        raise ValueError('trusted adapter has no mesh authority')
    if path:
        if not req.get('node_id') or req.get('mesh_version') != 1 or req.get('parent_unit_id'):
            raise ValueError('not an ordinary swarm participant')
        if req.get('supervisor_publication_required') and not f._published_worker_owner(req):
            raise ValueError('worker process identity changed')
    reason = f._admission_reason(tid, str(path) if path else '', waiting=waiting)
    if reason:
        raise ValueError(reason)
    return {'node_id': req.get('node_id', ''), 'agent_id': aid}, req


def mail(f, path, after):
    import forge_mesh as mesh
    tid = Path(path).resolve().parents[2].name
    with f._mutation_lock(tid):
        actor, _ = _actor(f, tid, path)
        plan = swarm.load(f._task_dir(tid))
        row = _index(plan).get(actor['node_id'], {})
        if row.get('status') != 'running':
            plan = _refresh(f, tid)
        inbox = mesh.view(plan, **actor)['inbox']
        return [dict(row, seq=i) for i, row in enumerate(inbox, 1) if i > after]


def _return(f, tid, receipt, plan):
    # Bind pages to the ready receipt, not to whatever a rework publishes later.
    if receipt.get('state') != 'ready':
        return receipt
    answers = {}
    for row in receipt.get('outcomes', []):
        nid = row['node_id']
        if row.get('result_sha256'):
            answers[nid] = page(f, tid, dict(row, id=nid), digest=row['result_sha256'],
                                limit=max(1, 32000 // len(receipt['outcomes'])))
    return dict(receipt, answers=answers)


def command(f, tid, action, args, request_id, path):
    import forge_mesh as mesh
    directory = f._task_dir(tid)
    try:
        with f._mutation_lock(tid):
            actor, req = _actor(f, tid, path, waiting=action == 'wait')
            if action == 'cancel':
                f._recover_swarm_transfers(tid)
            plan = _refresh(f, tid)
            if not plan:
                raise ValueError('create a swarm plan first')
            if action in ('view', 'read'):
                view = mesh.view(plan, **actor)
                if action == 'view':
                    return view
                node = _index(plan).get(args.get('target'))
                if not node:
                    raise ValueError('unknown participant')
                return page(f, tid, node, offset=args.get('offset', 0), limit=args.get('limit', 8000),
                            digest=args.get('result_sha256', ''))
            if not path and action not in ('spawn', 'send', 'cancel'):
                raise ValueError('coordinator action must be spawn, send or cancel')
            if action == 'wait' and req.get('role') == 'worker':
                if reason := f._detached_writer_reason(tid):
                    raise ValueError(reason)
            receipt = mesh.apply(plan, **actor, request_id=request_id, action=action, args=args)
            if path:
                plan['started'] = True  # also handles a participant of a pre-mesh plan
            if action in ('spawn', 'cancel', 'wait'):
                # Publish discovery before the transaction. An extra empty scan is
                # safe; missing a committed spawn after a crash is not.
                (directory / 'mesh.pending').touch()
            swarm.save(directory, plan)
            result = _return(f, tid, receipt, plan)
    except (ValueError, TypeError) as exc:
        return {'state': 'refused', 'reason': str(exc)}
    if action in ('spawn', 'cancel'):
        pump(f, tid)
    if action != 'wait' or receipt.get('state') != 'waiting':
        return result
    # This process owns the journal, but no model call or worktree mutation
    # is admitted while parked. The next tool result must reacquire BOTH caps.
    while True:
        pump(f, tid)
        f.tick_queued(tid)
        with f._mutation_lock(tid):
            current, req = _actor(f, tid, path, waiting=True)
            if current != actor:
                raise ValueError('wait owner changed')
            plan = _refresh(f, tid)
            if (mesh.ready(plan, actor['node_id'])
                    and not swarm.full(plan, swarm.occupied(plan, queued=False))
                    and not f._agent_capacity(tid, req, new_process=False)):
                receipt = mesh.finish_wait(plan, **actor, request_id=request_id)
                result = _return(f, tid, receipt, plan)
                swarm.save(directory, plan)
                return result
        time.sleep(0.5)


def _branch_stopped(f, tid, plan, aid):
    """Check every supervisor, including ordinary delegate children outside swarm.json."""
    import forge_mesh as mesh
    import forge_recovery
    roots = {aid} | {n['agent_id'] for n in mesh.branch(plan, aid) if n.get('agent_id')}
    members = roots | {row['id'] for row in f._units(tid, 'agents')
                       if any(f._in_subtree(tid, root, row['id']) for root in roots)}
    for member in members:
        unit = f._unit_dir(tid, 'agents', member)
        if not unit.exists() or forge_recovery.read_recovery(unit):
            continue  # reservation only, or an independently proved extinct boundary
        proof = f._read_json(unit / 'stop.json', {}) or {}
        if (proof.get('state') != 'settled' or not proof.get('result_sha256')
                or proof['result_sha256'] != f._result_identity(unit / 'result.json')):
            return False
    return True


def pump(f, tid):
    """Service committed additions even if the submitting worker exited."""
    import forge_mesh as mesh
    directory = f._task_dir(tid)
    hint = directory / 'mesh.pending'
    if not hint.is_file():
        return
    with f._mutation_lock(tid):
        if f._admission_reason(tid):
            return
        plan = _refresh(f, tid)
        stops = mesh.pending_stops(plan)
        for stop in stops:
            unit = directory / 'agents' / stop['agent_id']
            if f._empty_reservation(unit):
                # Preserve remnants of the interrupted write, outside the
                # physical roster. No request was published under this mutex.
                archive = directory / 'cancelled-reservations'
                archive.mkdir(exist_ok=True)
                unit.rename(archive / unit.name)
        ready = plan.get('started') and (bool(swarm.ready_nodes(plan)) or any(
            n.get('status') in ('starting', 'lost') and not n.get('mesh_cancel')
            and not (directory / 'agents' / n['agent_id'] / 'request.json').exists()
            for n in plan.get('nodes', []) if n.get('agent_id')))
        awaiting = plan.get('started') and any(n.get('status') in ('pending', 'starting') and not n.get('mesh_cancel')
                                                for n in plan.get('nodes', []))
        if not stops and not awaiting and not ready:
            hint.unlink(missing_ok=True)
    for stop in stops:
        aid = stop['agent_id']
        unit = directory / 'agents' / aid
        if (unit / 'request.json').is_file():
            f._stop_agent_branch(tid, aid)
        with f._mutation_lock(tid):
            plan = _refresh(f, tid)
            if stop not in mesh.pending_stops(plan):
                continue
            if _branch_stopped(f, tid, plan, aid):
                mesh.confirm_cancel(plan, **stop)
                swarm.save(directory, plan)
    if ready:
        f.swarm(tid, 'tick', _mesh_pump=True)
