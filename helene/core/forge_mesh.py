"""Logical Forge mesh transitions on the existing durable swarm plan.

The caller authenticates the worker request (empty identity means the coordinator),
serializes load/mutate/save with the task lock, and persists before replying. This
module does not launch, stop, or reserve physical workers. In particular, waiting
and readiness do not themselves prove that a slot or writer custody is available.
"""

from __future__ import annotations

from collections import defaultdict, deque
from copy import deepcopy
from forge_capacity import PRESSURE
import json
import re


_ROLES = {"scout", "worker", "reviewer"}
_TERMINAL = {"done", "awaiting_acceptance", "failed", "stopped", "stalled", "stale_dependencies"}
_LIVE_WAIT = {"running", "queued", "starting", "unknown"}


def _index(plan: dict) -> dict:
    if not plan or not isinstance(plan.get("nodes"), list):
        raise ValueError("a durable swarm plan is required")
    return {node["id"]: node for node in plan["nodes"]}


def _fields(args: dict, *allowed: str) -> None:
    if extra := args.keys() - set(allowed):
        raise ValueError(f"unknown mesh arguments: {', '.join(sorted(extra))}")


def _text(value, label: str, *, optional: bool = False) -> str:
    if not isinstance(value, str) or not (optional or value.strip()):
        raise ValueError(f"{label} must be a {'string' if optional else 'nonempty string'}")
    return value


def _strings(value, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list of strings")
    return [_text(item, label) for item in value]


def _targets(value, index: dict, label: str) -> list[str]:
    targets = _strings(value, label)
    if len(set(targets)) != len(targets):
        raise ValueError(f"{label} must not contain duplicate node ids")
    if missing := [target for target in targets if target not in index]:
        raise ValueError(f"unknown {label}: {', '.join(missing)}")
    return targets


def _actor(index: dict, node_id: str, agent_id: str) -> dict | None:
    if node_id == agent_id == "":
        return None
    node = index.get(node_id)
    if not agent_id or not node or node.get("agent_id") != agent_id:
        raise ValueError("mesh actor must be the current attempt of the named node")
    if node.get("status") != "running" or node.get("mesh_cancel"):
        raise ValueError("mesh actor is not running or has a cancellation fence")
    return node


def current_wait(node: dict) -> dict | None:
    """The wait belongs only to its still-open attempt; history is not a wait."""
    wait = node.get("mesh_wait")
    if (wait and wait["agent_id"] == node.get("agent_id")
            and node.get("status") in _LIVE_WAIT and not node.get("mesh_cancel")):
        return wait
    return None


def _outcome(node: dict) -> dict | None:
    cancel = node.get("mesh_cancel") or {}
    if cancel.get("state") == "pending" or node.get("status") not in _TERMINAL:
        return None
    digest = node.get("result_sha256") or ""
    if not ((node.get("agent_id") and digest) or cancel.get("state") == "confirmed"):
        return None  # missing/uncertain execution must not masquerade as an outcome
    row = {"node_id": node["id"], "agent_id": node.get("agent_id") or "",
           "status": node["status"], "result_sha256": digest}
    if node.get("request_sha256"):
        row["request_sha256"] = node["request_sha256"]
    if cancel.get("state") in {"confirmed", "already_terminal"}:
        row["cancellation"] = deepcopy(cancel)
    return row


def _accepted(node: dict) -> bool:
    return (node.get("status") == "done" and bool(node.get("result_sha256"))
            and node.get("accepted_sha256") == node["result_sha256"])


def _blockers(index: dict) -> dict[str, tuple[str, str]]:
    """Current impediments (reason, source node), not terminal dispositions.

    Pending nodes can still consume a future accepted revision. A queued attempt
    already binds specific inputs. Neither an unaccepted result nor a stale
    binding can be repaired by parking a worker. Propagate these observations
    through unstarted work only, in either storage order, without changing it.
    """
    blocked = {}
    children = defaultdict(list)
    for nid, node in index.items():
        status = node.get("status")
        if status in {"lost", "unknown", "blocked_identity", "admission_failed"}:
            blocked[nid] = (status, nid)
        elif status == 'queued' and str(node.get('queued_reason')).startswith(PRESSURE):
            # A parked parent still consumes RAM; let it decide how to unblock.
            blocked[nid] = ('resource_blocked', nid)
        elif status == "pending" and node.get("error"):
            blocked[nid] = ("admission_failed", nid)
        elif status in {"pending", "queued"} and not node.get("mesh_cancel"):
            bound = node.get("dependency_results") or {}
            for dep in node.get("deps") or []:
                other = index[dep]
                accepted = _accepted(other)
                if status == "queued" and (not accepted or bound.get(dep) != other["accepted_sha256"]):
                    blocked[nid] = ("stale_dependencies", dep)
                    break
                if accepted:
                    continue
                if other.get("status") in _TERMINAL or other.get("mesh_cancel"):
                    blocked[nid] = ("dependency_not_accepted", dep)
                    break
                children[dep].append(nid)
    queue = deque(blocked)
    while queue:
        dep = queue.popleft()
        for nid in children[dep]:
            if nid not in blocked:
                blocked[nid] = blocked[dep]
                queue.append(nid)
    return blocked


def _outcomes(index: dict, wait: dict) -> list[dict]:
    blocked = _blockers(index)
    results = []
    for nid in wait["targets"]:
        node = index[nid]
        if (row := _outcome(node)) is not None:
            results.append(row)
        elif nid in blocked:
            # Never offer a result page for e.g. an unknown unit with old bytes.
            reason, source = blocked[nid]
            results.append({"node_id": nid, "agent_id": node.get("agent_id") or "",
                            "status": node["status"], "observation": "nonterminal", "reason": reason,
                            "blocked_by": source, "blocker_status": index[source]["status"]})
    return results if wait["mode"] == "any" or len(results) == len(wait["targets"]) else []


def _can_progress(index: dict, candidate_id: str, candidate: dict) -> bool:
    """Least fixed point: all dependency edges, plus each wait's AND/OR gate.

    This detects structural deadlock, not whether an external action (e.g.
    a result disposition or custody reconciliation) will actually happen.
    """
    dependents = defaultdict(list)
    remaining = {}
    queue = deque()
    terminal = {nid for nid, node in index.items() if _outcome(node) is not None}
    for nid, node in index.items():
        wait = candidate if nid == candidate_id else current_wait(node)
        dependencies = []
        if node.get("status") in {"pending", "queued"} and not node.get("mesh_cancel"):
            for dep in node.get("deps") or []:
                if not _accepted(index[dep]):
                    dependencies.append(dep)
        targets = []
        needed = 0
        if wait:
            targets = [target for target in wait["targets"] if target not in terminal]
            if wait["mode"] == "all":
                needed = len(targets)
            elif len(targets) == len(wait["targets"]):
                needed = 1
        remaining[nid] = [len(dependencies), needed]
        for gate, edges in enumerate((dependencies, targets)):
            for target in edges:
                dependents[target].append((nid, gate))
        if not any(remaining[nid]):
            queue.append(nid)
    while queue:
        nid = queue.popleft()
        if nid == candidate_id:
            return True
        for other, gate in dependents[nid]:
            if remaining[other][gate]:
                remaining[other][gate] -= 1
                if not any(remaining[other]):
                    queue.append(other)
    return False


def _spawn(plan: dict, index: dict, actor: dict | None, args: dict) -> dict:
    _fields(args, "id", "brief", "role", "deps", "owns", "success_criteria", "phase", "model")
    nid = _text(args.get("id"), "node id")
    if not re.fullmatch(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9_])?", nid):
        raise ValueError("invalid node id (use 1–64 canonical swarm id characters)")
    if nid in index:
        raise ValueError(f"duplicate node id: {nid}")
    role = _text(args.get("role", actor["role"] if actor else "worker"), "role")
    if role not in _ROLES:
        raise ValueError("role must be scout|worker|reviewer")
    if actor and actor["role"] != "worker" and role == "worker":
        raise ValueError("a read-oriented participant cannot create an editing worker")
    node = {"id": nid, "parent_id": actor["id"] if actor else "", "role": role,
            "brief": _text(args.get("brief"), "brief"),
            "deps": _targets(args.get("deps", []), index, "dependencies"),
            "phase": _text(args.get("phase", ""), "phase", optional=True),
            "success_criteria": _strings(args.get("success_criteria", []), "success_criteria"),
            "owns": [p.replace("\\", "/") for p in _strings(args.get("owns", []), "owns")],
            "status": "pending", "agent_id": "", "attempts": []}
    if "model" in args:
        node["model"] = _text(args["model"], "model")
    plan["nodes"].append(node)
    return {"state": "spawned", "target": nid, "parent_id": node["parent_id"], "role": role}


def _send(plan: dict, index: dict, args: dict, identity: dict) -> dict:
    _fields(args, "target", "message")
    target = _text(args.get("target"), "target", optional=True)
    if target and target not in index:
        raise ValueError(f"unknown target: {target}")
    _text(args.get("message"), "message")
    box = index[target].setdefault("mesh_inbox", []) if target else plan.setdefault("mesh_inbox", [])
    box.append({"agent_id": identity["agent_id"], "request_id": identity["request_id"]})
    return {"state": "sent", "target": target}


def _wait(index: dict, actor: dict | None, args: dict, identity: dict) -> dict:
    _fields(args, "targets", "mode")
    if not actor:
        raise ValueError("only a running participant can enter a mesh wait")
    mode = _text(args.get("mode"), "mode")
    targets = _targets(args.get("targets"), index, "wait targets")
    if mode not in {"any", "all"} or not targets:
        raise ValueError("wait requires mode any|all and nonempty targets")
    if actor["id"] in targets:
        raise ValueError("a participant cannot wait for itself")
    wait = {"mode": mode, "targets": targets, **identity}
    if outcomes := _outcomes(index, wait):
        return {"state": "ready", "mode": mode, "targets": targets, "outcomes": outcomes}
    if not _can_progress(index, actor["id"], wait):
        raise ValueError("mesh wait would deadlock through waits or dependencies")
    actor["mesh_wait"] = wait
    return {"state": "waiting", "mode": mode, "targets": targets}


def _subtree(index: dict, target: str) -> list[str]:
    children = defaultdict(list)
    for nid, node in index.items():
        children[node.get("parent_id") or ""].append(nid)
    queue = deque([target])
    ordered = {}
    while queue:
        nid = queue.popleft()
        if nid in ordered:
            raise ValueError("cyclic mesh ownership")
        ordered[nid] = None
        queue.extend(children[nid])
    return list(ordered)


def branch(plan, agent_id):
    """Current physical slots of the selected logical participant and its children."""
    if not plan:
        return []
    index = _index(plan)
    target = next((nid for nid, n in index.items() if n.get('agent_id') == agent_id), None)
    return [index[nid] for nid in _subtree(index, target)] if target else []


def _cancel(index: dict, actor: dict | None, args: dict, identity: dict) -> dict:
    _fields(args, "target")
    target = _text(args.get("target"), "target")
    if target not in index:
        raise ValueError(f"unknown target: {target}")
    if actor and (target == actor["id"] or target not in _subtree(index, actor["id"])):
        raise ValueError("participants can only cancel their own descendants")
    subtree = _subtree(index, target)
    for nid in subtree:
        node = index[nid]
        if node.get("mesh_cancel"):
            continue
        unit = node.get("agent_id") or node.get("reserved_agent_id") or ""
        terminal = _outcome(node) is not None
        state = "already_terminal" if terminal else "pending" if unit else "confirmed"
        node["mesh_cancel"] = {"node_id": nid, "agent_id": unit, "by_node_id": identity["node_id"],
                               "by_agent_id": identity["agent_id"], "request_id": identity["request_id"],
                               "state": state}
        if terminal and unit:
            # An immutable result is not proof of exit for owned jobs or children.
            node["mesh_cancel"]["custody_pending"] = True
        node.pop("mesh_wait", None)
        if not unit and not terminal:
            node["status"] = "stopped"
    return {"state": "cancel_requested", "target": target, "node_ids": subtree}


def _exact(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def apply(plan: dict, *, node_id: str, agent_id: str, request_id: str, action: str, args: dict) -> dict:
    """Apply one command. Replaying a bound request returns its recorded receipt."""
    _text(node_id, "node_id", optional=True)
    _text(agent_id, "agent_id", optional=True)
    _text(request_id, "request_id")
    _text(action, "action")
    if not isinstance(args, dict):
        raise ValueError("mesh args must be an object")
    index = _index(plan)
    identity = {"node_id": node_id, "agent_id": agent_id, "request_id": request_id}
    try:
        command = json.loads(_exact({**identity, "action": action, "args": args}))
    except (ValueError, TypeError) as exc:
        raise ValueError("mesh args must be JSON values") from exc
    old = plan.get("mesh_ops", {}).get(agent_id, {}).get(request_id)
    if old is not None:
        if _exact(old["command"]) != _exact(command):
            raise ValueError("mesh request_id already bound to different intent")
        return deepcopy(old["receipt"])
    actor = _actor(index, node_id, agent_id)
    if actor and current_wait(actor):
        raise ValueError("mesh actor is already waiting")
    args = command["args"]
    if action == "spawn":
        receipt = _spawn(plan, index, actor, args)
    elif action == "send":
        receipt = _send(plan, index, args, identity)
    elif action == "wait":
        receipt = _wait(index, actor, args, identity)
    elif action == "cancel":
        receipt = _cancel(index, actor, args, identity)
    else:
        raise ValueError(f"unknown mesh action: {action}")
    receipt.update(identity)
    plan.setdefault("mesh_ops", {}).setdefault(agent_id, {})[request_id] = {"command": command, "receipt": receipt}
    return deepcopy(receipt)


def ready(plan: dict, node_id: str) -> list[str]:
    """Return target IDs with results or nonterminal observations; acquire no slot."""
    index = _index(plan)
    wait = current_wait(index.get(node_id, {}))
    return [out["node_id"] for out in _outcomes(index, wait)] if wait else []


def finish_wait(plan: dict, *, node_id: str, agent_id: str, request_id: str) -> dict:
    """After capacity admission, freeze current observations and release the same attempt."""
    index = _index(plan)
    op = plan.get("mesh_ops", {}).get(agent_id, {}).get(request_id) or {}
    command = op.get("command") or {}
    if not agent_id or command.get("action") != "wait" or command.get("node_id") != node_id:
        raise ValueError("unknown bound mesh wait request")
    if op["receipt"]["state"] == "ready":
        return deepcopy(op["receipt"])
    actor = _actor(index, node_id, agent_id)
    wait = current_wait(actor)
    if not wait or wait["request_id"] != request_id:
        raise ValueError("mesh wait is no longer current")
    if not (outcomes := _outcomes(index, wait)):
        raise ValueError("mesh wait is not yet ready")
    receipt = {**op["receipt"], "state": "ready", "outcomes": outcomes}
    op["receipt"] = receipt
    actor.pop("mesh_wait")
    return deepcopy(receipt)


def view(plan: dict, *, node_id: str, agent_id: str) -> dict:
    """List topology and only the authenticated participant's addressed inbox."""
    index = _index(plan)
    actor = _actor(index, node_id, agent_id)
    inbox = []
    ops = plan.get("mesh_ops", {})
    for ref in (actor if actor is not None else plan).get("mesh_inbox", []):
        command = ops[ref["agent_id"]][ref["request_id"]]["command"]
        inbox.append({"node_id": command["node_id"], **ref, **command["args"]})
    nodes = [{key: value for key, value in node.items()
              if key in {"id", "parent_id", "role", "status", "agent_id", "result_sha256", "accepted_sha256", "queued_reason"}}
             for node in index.values()]
    for projection, node in zip(nodes, index.values()):
        projection.setdefault("parent_id", "")
        projection["deps"] = list(node.get("deps") or [])
        projection["waiting"] = current_wait(node) is not None
        projection["cancel_state"] = (node.get("mesh_cancel") or {}).get("state", "")
        projection["stop_pending"] = _stop_pending(node.get("mesh_cancel") or {})
    return {"nodes": nodes, "inbox": inbox, "wait": deepcopy(current_wait(actor)) if actor else None}


def _stop_pending(cancel: dict) -> bool:
    # Older already_terminal fences have no custody proof either.
    return (cancel.get("state") == "pending" or
            (cancel.get("state") == "already_terminal" and bool(cancel.get("agent_id"))
             and cancel.get("custody_pending", True)))


def pending_stops(plan: dict) -> list[dict]:
    """Return physical identities still owed cancellation/custody reconciliation."""
    return [{"node_id": node["id"], "agent_id": cancel["agent_id"]}
            for node in _index(plan).values()
            if _stop_pending(cancel := node.get("mesh_cancel") or {})]


def confirm_cancel(plan: dict, *, node_id: str, agent_id: str) -> bool:
    """Acknowledge this exact cancellation target after external custody proof."""
    node = _index(plan).get(node_id) or {}
    cancel = node.get("mesh_cancel") or {}
    if not agent_id or cancel.get("agent_id") != agent_id:
        raise ValueError("mesh cancellation identity changed")
    if not _stop_pending(cancel):
        return False
    if agent_id != (node.get("agent_id") or node.get("reserved_agent_id")):
        raise ValueError("mesh cancellation attempt is no longer current")
    if cancel["state"] == "already_terminal":
        cancel["custody_pending"] = False
        return True
    cancel["state"] = "confirmed"
    if node.get("status") not in _TERMINAL or not node.get("result_sha256"):
        node["status"] = "stopped"
    return True
