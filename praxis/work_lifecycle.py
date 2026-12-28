"""Opt-in operational work. Each linked TASK.md commits its state AND receipts atomically.

Separate namespace under work_store: ordinary for_run()/settle() must never choose
a multi-run project by the first matching chat. Forge owns the actual artifacts.
No text classification, ambient work selection or independent scheduler here.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Callable

import run_manager
import telegram_topics
import tool_offerings
import work_store
from forge_outcome import Outcome, Execution
import work_receipts
import work_barrier as barrier

SCHEMA = "praxis.work.linked.pilot.v2"
ROOT = re.compile(r"code-[a-f0-9]{8}")
PAUSED = {"blocked", "deferred"}
CLOSED = {"done", "dropped"}
STOPPED = PAUSED | CLOSED | {"uncertain", "reporting"}
CHOICES = {"continue": "active", "resume": "active", "defer": "deferred",
           "block": "blocked", "drop": "dropped", "finish": "done"}


class Conflict(ValueError):
    """A stale, unverifiable or ambiguous request. No automatic retry."""


class AssignmentChanged(Conflict):
    """A different aggregate cannot consume this particular wait."""


def enabled() -> bool:
    return os.getenv("PRAXIS_LINKED_WORK") == "pilot-v2"


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _check(value, message):
    if not value:
        raise Conflict(message)


def _text(value):
    _check(isinstance(value, str) and value.strip(), "missing text")
    return value.strip()


def _location(base, root):
    _check(isinstance(root, str) and ROOT.fullmatch(root), "invalid Forge root")
    return work_store._root(base=base) / "linked" / root


def task(base, root):
    _location(base, root)
    path = Path(base) / "memory" / ".forge" / "tasks" / root / "task.json"
    row = json.loads(path.read_bytes())
    _check(row.get("id") == root, "root mismatch")
    return row


def read(base, root):
    path = _location(base, root) / "TASK.md"
    try:
        row, _ = work_store._parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return validate(row, root)


def validate(row, root):
    """Validate a freshly parsed card. Reading old versions never rewrites them."""
    fingerprint = row.pop("state_sha256", None)
    _check(fingerprint == digest(row), "damaged linked work state")
    _check(row.get("schema") == SCHEMA and row.get("root_id") == root
           and row.get("id") == "linked-" + root and row["revision"] == len(row["history"]),
           "invalid linked card")
    if "author_phase" not in row:
        # Project old v2 without editing the file. Technical failures used to
        # replace the reason and phase. Recover the last authored values.
        phase = row["phase"]
        row["author_phase"] = phase if phase in PAUSED | CLOSED else "active"
        if phase == "uncertain":
            if row.get("claim"):
                row["claim"]["run_unverified"] = True
            hold(row, row.get("reason") or "legacy uncertainty", list(row["results"]))
            row["reason"] = ""
            for e in reversed(row["history"]):
                if e["action"] in CHOICES and _authored(row, e, "coding_session"):
                    row["reason"] = e.get("reason", "")
                    if not any(x.get("resumed") for x in row["history"][e["revision"]:]):
                        row["author_phase"] = CHOICES[e["action"]]
                    break
    _check(row["author_phase"] in PAUSED | CLOSED | {"active"}, "invalid author phase")
    import work_reporting
    row.setdefault("report", None)
    work_reporting.validate(row)
    barrier.validate(row)
    _project(row)
    return row


def hold(row, reason, keys, *, state="needs_reconciliation", attempt=None):
    prior = row.get("reconciliation") or {}
    problem = dict(state=state, reason=reason, keys=sorted(set(keys) | set(prior.get("keys", ()))))
    if attempt or prior.get("attempt"):
        problem["attempt"] = attempt or prior["attempt"]
    row["reconciliation"] = problem


def eligible(item):
    return (item.get("expected") and not item["muted"] and not item["decision"]
            and not item.get("superseded") and not item.get("settled") and not item["shown"])


def claim_keys(claim):
    """Every result a claim reserves: its original keys, then each supplement's.

    A supplement joins a result that arrived while the claim's run was active.
    Until that run ends, none of them may be reserved, polled or replaced apart
    from the others. Claims written before supplements existed carry none.
    """
    claim = claim or {}
    keys = list(claim.get("keys", ()))
    for supplement in claim.get("supplements") or ():
        _check(isinstance(supplement, dict) and isinstance(supplement.get("keys"), list),
               "invalid linked supplement")
        keys.extend(key for key in supplement["keys"] if key not in keys)
    return keys


def _project(row):
    """Compatibility phase is a view. Only an authored action or its condition
    changes author_phase. A reservation never confers permission to deliver.
    """
    items = row["results"].values()
    claim = row["claim"]
    problem = row.get("reconciliation")
    pending = any(i.get("expected") and not i["muted"] and not i["decision"]
                  and not i.get("superseded") for i in items)
    row["delivery_state"] = (problem["state"] if problem else
                             "presented" if claim and claim.get("proof") else
                             "reserved" if claim else "ready" if any(map(eligible, items)) else
                             "settled" if any(i.get("settled") for i in items) else "idle")
    import work_reporting
    due = (row.get("report") or {}).get("decision_revision") and work_reporting.pending(row)
    row["phase"] = ("reporting" if due else row["author_phase"] if row["author_phase"] != "active" else
                    "uncertain" if problem else "ready" if pending else
                    "waiting" if row["waits"] else "active")


def expects_worker(base, root, uid):
    """An exact assignment can outlive the ordinary event backfill window."""
    row = read(base, root)
    if not row or row["author_phase"] in CLOSED or not row["waits"]:
        return False
    fact = work_receipts.lookup(base, root, uid)
    return (fact["verified"] and fact["kind"] == "worker" and fact["target"] in row["waits"]
            and _verified(task(base, root))["seal"] == row["start_seal"])


def roots(base):
    folder = work_store._root(base=base) / "linked"
    try:
        entries = sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    return [p.name for p in entries if ROOT.fullmatch(p.name) and (p / "TASK.md").is_file()]


def _authored(row, entry, tool):
    """Check the saved direct call and its receipt, never the text of the decision."""
    origin = entry.get("origin") or {}
    if not isinstance(origin, dict) or origin.get("tool") != tool:
        return False
    key = digest([origin.get("run_id"), origin.get("call_id")])
    call = row["calls"].get(key, {})
    receipt = call.get("receipt", {})
    return (origin.get("call_key") == key and call.get("origin") == origin
            and receipt.get("root_id") == row["root_id"] and receipt.get("id") == row["id"]
            and (entry.get("action") not in ("wait", "wait_all") or all(
                receipt.get(k) == entry.get(k) for k in ("wake_armed", "wake_state", "wake_note")))
            and (entry.get("action") != "wait_all" or (
                receipt.get("timer_created") is False and entry.get("timer_created") is False
                and receipt.get("route") == entry.get("route") == "forge_event"
                and all(receipt.get(k) == entry.get(k) for k in ("received", "missing", "state"))))
            and all(receipt.get(k) == entry.get(k) for k in
                    ("revision", "action", "phase", "resume_on", "resume_barrier", "target", "evidence_scope",
                     "barrier_id", "targets", "wait_goal",
                     "results", "checks", "personal_proofs", "blocked_by", "automatic_return",
                     "report_kind", "final_report_due")))


def last_decision(row):
    """Only a direct work choice counts. Events and waits can change updated_at."""
    history = row["history"]
    for index in range(len(history) - 1, -1, -1):
        entry = history[index]
        action = entry.get("action")
        if action not in ("continue", "defer", "block", "resume", "finish", "drop"):
            continue
        if (entry.get("revision") != index + 1 or
                entry.get("evidence_scope") != "authored decision only" or
                not _authored(row, entry, "coding_session")):
            return {"unverified": True}  # Never fall back to an older decision.
        at = entry.get("at")
        try:
            if datetime.fromisoformat(at).tzinfo is None:
                return {"unverified": True}
        except (TypeError, ValueError, OverflowError):
            return {"unverified": True}
        choice = {"action": action, "at": at, "revision": index + 1}
        if action != "defer":
            return choice
        bid = entry.get("resume_barrier")
        if bid:
            choice["resume_barrier"] = bid
            condition = barrier.view(row)
            if (not condition or condition["id"] != bid or entry.get("resume_on")
                    or condition["created_revision"] >= choice["revision"]
                    or condition["state"] == "needs_reconciliation"):
                choice["condition"] = "unknown"
            elif condition["selected"] and row["author_phase"] == "deferred":
                choice["condition"] = "cancelled" if condition["state"] == "cancelled" else "pending"
            elif (condition["ready_revision"] and row["author_phase"] == "active"
                  and all(row["results"][k].get("via_barrier") == bid for k in barrier.members(row).values())):
                choice["condition"] = "met"
            else:
                choice["condition"] = "unknown"
            return choice
        target = entry.get("resume_on")
        if target:
            wait = row["waits"].get(target, {})
            registered = any(e.get("action") == "wait" and e.get("target") == target
                             and _authored(row, e, "remind_self") for e in history[:index])
            if (registered and row["phase"] == "deferred" and row.get("resume_on") == target
                    and wait.get("verified") and wait.get("target") == target
                    and wait.get("root") == row["root_id"]):
                choice["condition"] = "pending"
            elif (registered and row["phase"] == "deferred" and row.get("resume_on") == target
                  and any(i.get("expected") and not i.get("superseded") and i["fact"]["target"] == target
                          and Outcome.read(i["fact"]).execution == Execution.CANCELLED
                          for i in row["results"].values())):
                choice["condition"] = "cancelled"
            elif (registered and not row.get("resume_on") and row["author_phase"] == "active"
                  and any(i.get("via_condition") and not i.get("superseded") and i["fact"]["target"] == target
                          and Outcome.read(i["fact"]).can_release_pause
                          for i in row["results"].values())):
                choice["condition"] = "met"
            else:
                choice["condition"] = "unknown"
        elif row["phase"] != "deferred" or row.get("resume_on") or row.get('resume_barrier'):
            choice["condition"] = "unknown"
        elif entry.get('automatic_return') is False:
            choice['condition'] = 'manual'
        return choice
    return None


def view(row, *, base=None):
    choice = last_decision(row)
    condition = barrier.view(row, base)
    extra = {"reporting_choice": row["reporting_choice"]} if "reporting_choice" in row else {}
    if (choice or {}).get('action') == 'block' or (choice or {}).get('condition') == 'manual':
        entry = row["history"][choice["revision"] - 1]
        extra.update({k: entry[k] for k in ("blocked_by", "automatic_return", "report_kind", "final_report_due")
                      if k in entry})
    if condition and condition["state"] == "needs_reconciliation" and (choice or {}).get("resume_barrier"):
        choice["condition"] = "unknown"
    return {k: row[k] for k in ("id", "root_id", "phase", "revision", "goal", "next_move",
                                "reason", "criteria", "updated_at", "source_run", "bounds")} | {
        **extra,
        **({"report_required": True, "report_state": row["report"]["delivery"]["state"],
            "report_revision": row["report"]["decision_revision"]} if row.get("report") else {}),
        "requirements": row.get("requirements"),
        "last_decision": choice,
        "author_phase": row["author_phase"], "delivery_state": row["delivery_state"],
        "reconciliation": row.get("reconciliation"),
        "condition_state": (choice or {}).get("condition", ""),
        "resume_on": row.get("resume_on", ""),
        "resume_barrier": row.get("resume_barrier", ""), "return_barrier": condition,
        "findings": {x["fact"]["review_id"]: x["fact"]["subject_sha256"]
                     for x in row["results"].values() if x["fact"]["kind"] == "review"
                     and not x.get("superseded") and x["fact"].get("verdict") == "findings"
                     and Outcome.read(x["fact"]).can_finish_wait},
        "outcomes": [{"item": item["fact"]["item"], "key": key,
                      "wait_goal": item.get("wait_goal", ""),
                      "status": item["fact"]["status"], "expected": item.get("expected", False),
                      "muted": bool(item["muted"]), "paused": bool(item.get("paused")),
                      "quiet": bool(item.get("quiet")),
                      "kind": item["fact"]["kind"], "verdict": item["fact"].get("verdict"),
                      "shown": bool(item.get("shown")), **Outcome.read(item["fact"]).fields()}
                     for key, item in row["results"].items()
                     if not item.get("decision") and not item.get("superseded")],
        "pending_count": sum(not x.get("decision") and not x.get("superseded")
                             for x in row["results"].values()),
        "reserved_run": (row.get("claim") or {}).get("run_id", ""),
        "unresolved_since": row.get("unresolved_since", ""),
        "waiting_for": sorted(row["waits"]),
        "wait_goals": {k: v.get("wait_goal", "") for k, v in row["waits"].items()},
    }


def list_cards(base):
    return [view(read(base, root), base=base) for root in roots(base)]


def _save(base, row, action, **fields):
    _project(row)
    if row.get("report"):
        import copy
        previous = next((e["report_snapshot"] for e in reversed(row["history"]) if "report_snapshot" in e), None)
        if previous != row["report"]:
            fields["report_snapshot"] = copy.deepcopy(row["report"])
    b = row.get("return_barrier")
    if not b:
        row.pop("return_barrier", None)
    elif b["ready_revision"] == row["revision"] + 1:
        fields.update(ready_barrier=b["id"], ready_keys=list(barrier.members(row).values()))
    row["revision"] += 1
    row["updated_at"] = work_store._now()
    row["history"].append(dict(revision=row["revision"], at=row["updated_at"],
                               action=action, phase=row["phase"], author_phase=row["author_phase"],
                               delivery_state=row["delivery_state"], **fields))
    if row.get("report") is None:
        row.pop("report", None)
    # Atomic fsync/replace, including the operation receipt. No two-file commit.
    body = "# " + row["goal"] + "\n\n" + row["next_move"] + "\n"
    text = work_store._dump(dict(row, state_sha256=digest(row)), body)
    # Frontmatter is one JSON value per line, including Unicode line separators.
    for separator in ("\u0085", "\u2028", "\u2029"):
        text = text.replace(separator, json.dumps(separator)[1:-1])
    run_manager._atomic_bytes(_location(base, row["root_id"]) / "TASK.md", text.encode())
    return row


def matches_dispatch(tool, raw, args):
    """Compare the wire call to its actual host projection. Keep the raw call for receipts."""
    return (isinstance(raw, dict) and isinstance(args, dict)
            and digest(tool_offerings.dispatch_input(tool, raw)) == digest(args))


def _choice(raw):
    # Strict providers pad optional object members too. Only the declared optional
    # work fields may be absent. Preserve false, zero, empty arrays and nested evidence.
    allowed = {"action", "bounds", "next_move", "revision", "reason", "resume_on", "resume_barrier", "results",
               "checks", "requirements", "observation", "report_required", "report_text", "cancel_reason", "blocked_by", "automatic_return"}
    _check(isinstance(raw, dict) and set(raw) <= allowed, "explicit work fields required. Remove unknown keys.")
    return tool_offerings.without_nulls(raw)


def _identity(execution, ctx, tool, args):
    _check(ctx is not None and isinstance(execution, dict) and execution.get("tool") == tool
           and execution.get("run_id") == ctx.run_id and ctx.run_id and execution.get("call_id")
           and digest(execution.get("args")) == digest(args), "unbound tool call")
    model = execution.get("model_request") or {}
    _check(isinstance(model, dict) and model.get("tool") == tool
           and matches_dispatch(tool, model.get("args"), args),
           "only a direct host-bound call may choose work. Use the native tool directly.")
    return {"run_id": ctx.run_id, "call_id": execution["call_id"], "tool": tool,
            "call_key": digest([ctx.run_id, execution["call_id"]]),
            "request_sha256": digest(model)}


def accept(execution, ctx, channel, *, goal, criteria, choice):
    """Capture provenance before the first Forge side effect. No owner inference."""
    _check(enabled(), "linked work is off")
    args = (execution or {}).get("args") or {}
    origin = _identity(execution, ctx, "coding_session", args)
    _check(args.get("action") == "start" and args.get("scope", "self") == "self"
           and digest(args.get("work")) == digest(choice) and args.get("goal") == goal
           and args.get("success_criteria") == criteria, "start arguments changed")
    choice = _choice(choice)
    _check(set(choice) - {"reason", "requirements", "report_required"} == {"action", "bounds", "next_move"}
           and choice["action"] == "accept",
           "explicit acceptance required. Set work.action=accept, bounds and next_move. "
           "Leave revision, results, checks and resume_on null. Do not retry unchanged.")
    _check(isinstance(criteria, list) and criteria, "missing criterion")
    extra = {}
    if "requirements" in choice:
        import work_observations
        extra["requirements"] = work_observations.requirements(choice["requirements"], criteria)
    chat = str(ctx.origin_chat_id or "")
    route = telegram_topics.route_from_conversation_id(chat) if chat else None
    msg = getattr(channel, "origin_message_id", None)
    ids = list(ctx.origin_message_ids or ())
    _check(chat and ids and (msg or len(ids) == 1), "explicit source conversation and message required")
    if channel is not None:
        _check(str(channel.chat_id or "") == chat and channel.scope == ctx.scope,
               "channel switched during acceptance")
    if msg:
        _check(msg in ids, "unverified message")
    address = {"channel": ("matrix" if chat.startswith("matrix:") else "telegram") if chat else "internal", "scope": ctx.scope,
               "chat": chat, "room": route.peer_id if route else "",
               "topic": route.topic_id if route else None, "messages": ids,
               "reply_to": msg or (ids[0] if len(ids) == 1 else None),
               "delivery_chat": str(ctx.delivery_chat_id or "")}
    if "report_required" in choice:
        import work_reporting
        _check(type(choice["report_required"]) is bool, "explicit reporting choice required")
        extra["reporting_choice"] = choice["report_required"]
        if choice["report_required"]:
            extra["promise"] = work_reporting.promise(ctx, channel, address, origin)
    return dict(schema=SCHEMA, origin=origin, address=address, bounds=_text(choice["bounds"]),
                durable_source=bool(ctx.context_snapshot), reason=_text(choice["reason"]) if "reason" in choice else "",
                goal=_text(goal), criteria=[_text(c) for c in criteria],
                next_move=_text(choice["next_move"]), **extra)


def stamp(record, acceptance):
    """Called inside forge.start, before writing the task. Internal starts omit this."""
    _check(enabled() and acceptance.get("schema") == SCHEMA, "not a linked start")
    record["linked_work"] = dict(acceptance, root_id=record["id"])
    if "requirements" in acceptance:
        record["linked_work"]["workspace_root"] = record["root"]
    record["linked_work"]["seal"] = digest(record["linked_work"])
    _verified(record)


def _verified(record):
    proof = dict(record["linked_work"])
    seal = proof.pop("seal")
    origin = proof["origin"]
    ctx = record["run_context"]
    address = proof["address"]
    _check(proof["schema"] == SCHEMA and digest(proof) == seal
           and proof["root_id"] == record["id"] == ctx["forge_task_id"]
           and ctx["run_id"] == origin["run_id"] and origin["tool"] == "coding_session"
           and ctx["scope"] == address["scope"]
           and str(ctx.get("origin_chat_id") or "") == address["chat"]
           and ("origin_chat" not in record or str(record["origin_chat"] or "") == address["chat"])
           and list(ctx.get("origin_message_ids") or []) == address["messages"]
           and str(ctx.get("delivery_chat_id") or "") == address["delivery_chat"]
           and record["goal"] == proof["goal"] and record["success_criteria"] == proof["criteria"],
           "inconsistent start receipt")
    return record["linked_work"]


def materialize(base, root):
    """A crash after task.json and before TASK.md never needs another Forge start."""
    _check(enabled(), "linked work is off")
    proof = _verified(task(base, root))
    with work_store._Lock(_location(base, root)):
        _check(enabled(), "linked work is off")
        row = read(base, root)
        if row is not None:
            _check(row["start_seal"] == proof["seal"], "start identity changed")
            return row
        row = dict(schema=SCHEMA, id="linked-" + root, root_id=root, revision=0,
                   start_seal=proof["seal"], source_run=proof["origin"]["run_id"],
                   durable_source=proof["durable_source"],
                   address=proof["address"], goal=proof["goal"], criteria=proof["criteria"],
                   bounds=proof["bounds"], next_move=proof["next_move"], reason=proof.get("reason", ""),
                   author_phase="active", results={}, waits={}, claim=None, history=[], calls={})
        if "reporting_choice" in proof:
            row["reporting_choice"] = proof["reporting_choice"]
        if "promise" in proof:
            import work_reporting
            row["report"] = work_reporting.initial(proof["promise"])
        if "requirements" in proof:
            row["requirements"] = proof["requirements"]
        _check(enabled(), "linked work is off")
        return _save(base, row, "accept", origin=proof["origin"])


def locate(base, origin):
    """Check a retry against stamped roots under the acceptance lock."""
    found = []
    folder = Path(base) / "memory" / ".forge" / "tasks"
    for path in folder.glob("code-*/task.json"):
        record = json.loads(path.read_bytes())
        proof = record.get("linked_work") or {}
        if (proof.get("origin") or {}).get("call_key") == origin["call_key"]:
            _check(_verified(record)["origin"] == origin, "acceptance replay changed arguments")
            found.append(path.parent.name)
    _check(len(found) <= 1, "ambiguous root")
    return found[0] if found else None


def admit(row, ctx):
    """A personal return or the exact accepting run, never chat equality."""
    return ctx is not None and (
        (not row.get("private") and ctx.run_id == row["source_run"] and ctx.scope == row["address"]["scope"]
         and str(ctx.origin_chat_id or "") == row["address"]["chat"])
        or (ctx.scope == "owner" and ctx.principal_id == "praxis:self"))


def _call(row, origin):
    old = row["calls"].get(origin["call_key"])
    if old:
        _check(old["origin"] == origin, "call id reused with different arguments")
        return old["receipt"]


def register(base, row, origin, *, action, reason="", next_move="", **fields):
    """Called under _Lock only. Receipts are the result of this revision, even on replay."""
    if origin["run_id"] != row["source_run"]:
        row["private"] = True
    row["reason"], row["next_move"] = reason, next_move
    _project(row)
    receipt = dict(id=row["id"], root_id=row["root_id"], phase=row["phase"],
                   revision=row["revision"] + 1, action=action, **fields)
    row["calls"][origin["call_key"]] = dict(origin=origin, receipt=receipt)
    _save(base, row, action, origin=origin, reason=reason, next_move=next_move, **fields)
    if action in ("resume", "wait", "wait_all") and row["delivery_state"] == "ready":
        # Even an already ACKed publication can become eligible again. No
        # synthetic event: let the normal pump recheck the durable card.
        import work_return
        work_return.request_scan(base)
    return receipt


def _release_paused(row):
    # Both explicit resume and satisfaction of the named wait release the same set.
    claim = row.get("claim")
    _check(not (claim or {}).get("close_only"), "close the previous return before resuming")
    # Only remove the authored pause from an existing run. A quiet result
    # independently revokes delivery. A stale, uncreated reservation must
    # still be released by capture and rebuilt with the new decision.
    if (claim and claim.get("created") and not any(
            row["results"][k].get("quiet") for k in claim_keys(claim))):
        claim.pop("stop_requested", None)
    b = row.get("return_barrier")
    for item in row["results"].values():
        if b and item.get("barrier_id") == b["id"] and not b["ready_revision"]:
            continue
        # A confirmed poll during a pause remains usable evidence. Its proof,
        # not the pause bit, prevents a second presentation in eligible().
        if (item.get("paused") and item.get("expected") and not item.get("quiet")
                and not item.get("superseded") and not item["decision"]):
            item["muted"] = item["paused"] = False


def replaceable(row, key):
    item = row["results"][key]
    if item.get("barrier_id") and (row.get("return_barrier") or {}).get("ready_revision"):
        return False
    return (key not in claim_keys(row.get("claim"))
            and not any(item.get(k) for k in ("shown", "settled", "decision", "polls")))


def supersede(row, item, winner):
    """Replace evidence, never carry its authority into a different generation."""
    if item.get("via_condition"):
        last = last_decision(row) or {}
        if last.get("unverified"):
            raise Conflict("cannot establish which decision released the pause")
        target = item["fact"]["target"]
        if (row["author_phase"] == "active" and last.get("action") == "defer"
                and row["history"][last["revision"] - 1].get("resume_on") == target):
            # Restore only the still-current authored condition. The caller may
            # release it again with the verified replacement, never by inheritance.
            row["author_phase"] = "deferred"
            row["resume_on"] = target
            for pending in row["results"].values():
                if eligible(pending):
                    pending["paused"] = pending["muted"] = True
            if row.get("claim"):
                row["claim"]["stop_requested"] = True
        item["via_condition"] = False
    item.update(muted=True, superseded=winner)


def satisfy_condition(row, fact):
    """Apply an existing authored condition only to the verified winner."""
    if (row["author_phase"] != "deferred" or row.get("resume_on") != fact["target"]
            or not Outcome.read(fact).can_release_pause):
        return False
    _release_paused(row)
    row["resume_on"] = ""
    row["author_phase"] = "active"
    return True


def decide(base, root, execution, ctx, choice, *, resolve_result: Callable,
           verify_shown: Callable | None = None, reconcile: Callable | None = None,
           manager=None):
    """Bind decisions to revision and verified inputs. A completed run is no decision."""
    _check(enabled() and isinstance(choice, dict), "expected a work decision")
    args = {"action": "work", "task_id": root, "work": choice}
    origin = _identity(execution, ctx, "coding_session", args)
    choice = _choice(choice)
    action = choice.get("action")
    _check(set(choice) <= {"action", "revision", "reason", "next_move", "results", "checks", "resume_on", "resume_barrier",
                            "report_text", "report_required", "blocked_by", "automatic_return"}
           and isinstance(action, str) and action in CHOICES.keys() | {"reconcile"},
           "invalid work decision")
    with work_store._Lock(_location(base, root)):
        row = read(base, root)
        _check(row and admit(row, ctx), "no selected work")
        old = _call(row, origin)
        if old:
            return old
        _check(type(choice.get("revision")) is int and choice["revision"] == row["revision"],
               "stale work revision")
        import work_reporting
        work_reporting.require_release(row, manager)
        before = row["author_phase"]
        problem = row.get("reconciliation")
        if action == "reconcile":
            _check(problem and reconcile and ctx.scope == "owner" and ctx.principal_id == "praxis:self",
                   "no private reconciliation pending")
            _check(set(choice) <= {"action", "revision", "reason", "next_move", "results"},
                   "reconcile does not change the decision")
            note = _text(choice.get("reason"))
            reconcile(row, choice.get("results", []))
            # A returned promise needs an independently verifiable repair.
            # Refuse before register saves the release, while it can be retried.
            repaired = problem.get('reconciled_run') or {}
            if row.get('report') and repaired.get('proof') and repaired.get('run_unverified'):
                _check(work_reporting._pause_context(ctx), 'reconcile the interrupted return in a private window')
            return register(base, row, origin, action=action, reason=row["reason"],
                            next_move=row["next_move"], problem=problem, note=note,
                            selected=choice.get("results", []))
        _check(row["phase"] != "reporting", "report or reconcile the outstanding decision first")
        _check(before not in CLOSED, "work is closed")
        owner = (row["claim"] or {}).get("run_id")
        lift_only = (action == "resume" and ctx.scope == "owner" and ctx.principal_id == "praxis:self"
                     and not choice.get("results") and not problem)
        _check(not owner or owner == ctx.run_id or action in ("block", "defer", "drop") or lift_only,
               "another run owns this work")
        _check(before not in PAUSED or action in ("resume", "drop"), "resume explicitly")
        _check(action != "resume" or before in PAUSED, "no pause")
        if problem and action not in ("block", "defer", "drop"):
            _check(problem["state"] == "retryable" and reconcile and action in ("continue", "resume"),
                   "work needs explicit reconciliation")
            reconcile(row, [])
        reason = _text(choice.get("reason"))
        move = "" if action in ("drop", "finish") else _text(choice.get("next_move"))
        keys = choice.get("results", [])
        _check(isinstance(keys, list) and all(isinstance(k, str) and k in row["results"] for k in keys)
               and len(set(keys)) == len(keys),
               "unknown receipts: results must contain distinct shown Forge keys, not criterion numbers or personal keys")
        outcomes = {}
        for k in keys:
            item = row["results"][k]
            # An interim notice did not consume successful evidence. A later
            # finish may present it again to the *same* source/proof checks.
            retained = action == "finish" and item["decision"] and any(
                e["action"] == "block" and e.get("report_kind") == "blocker"
                and e["origin"]["call_key"] == item["decision"] and k in e["results"]
                and _authored(row, e, "coding_session") for e in row["history"])
            _check((not item["decision"] or retained) and item.get("shown") and not item.get("superseded"),
                   "result has not been shown or already decided")
            fresh = resolve_result(item["fact"])
            outcomes[k] = Outcome.read(fresh)
            _check(outcomes[k].can_finish_wait and fresh.get("key") == k
                   and fresh.get("root") == root and work_receipts.matches_target(item["fact"], fresh),
                   "result version changed")
        if "resume_on" in choice:
            _check(action == "defer" and isinstance(choice["resume_on"], str)
                   and choice["resume_on"] in row["waits"]
                   and not row["waits"][choice["resume_on"]].get("barrier_id"),
                   "condition must name an open wait")
        if "resume_barrier" in choice:
            b = row.get("return_barrier")
            _check(action == "defer" and "resume_on" not in choice and b
                   and choice["resume_barrier"] == b["id"] and not problem
                   and not any(row["results"][k]["shown"] or k in claim_keys(row.get("claim"))
                               for k in barrier.members(row).values()), "name one unpresented barrier")
        checks = choice.get("checks", [])
        proof_fields = {}
        _check(action == "block" or "blocked_by" not in choice, "blocked_by is only for block")
        # Old cards and outstanding calls retain their original pause contract.
        # No classifier decides who owns the next step: the author names the dependency.
        if action == "block" and ("reporting_choice" in row or "blocked_by" in choice):
            dependency = choice.get("blocked_by")
            _check(isinstance(dependency, str) and dependency.strip(),
                   "block has no automatic return. Name the external dependency in blocked_by. "
                   "If the next move is yours, act now or continue and arrange a return; "
                   "use defer for a deliberate pause or a registered condition.")
            proof_fields.update(blocked_by=dependency.strip(), automatic_return=False)
        import work_exit
        manual = 'automatic_return' in choice
        if manual:
            _check(work_exit.enabled() and action == 'defer' and choice['automatic_return'] is False
                   and not keys and 'resume_on' not in choice and 'resume_barrier' not in choice,
                   'manual pause needs defer, automatic_return=false, results=[] and no condition')
            proof_fields.update(automatic_return=False, return_warning=work_exit.WARNING,
                                final_report_due=work_reporting.pending(row))
        if work_exit.enabled():
            if choice.get('resume_on'):
                _check(work_exit.viable_wait(base, row['waits'][choice['resume_on']]),
                       'result will not wake this case; inspect it and choose a different return')
            if action == 'defer' and not manual:
                import agent
                from core import events
                _check(events.enabled() and agent.linked_report_available(),
                       'no direct coding_session or remind_self on return or events disabled; inspect the profile')
            if choice.get('resume_barrier'):
                condition = barrier.view(row, base)
                _check(condition and condition['state'] == 'pending' and not condition['held_quiet']
                       and all(work_exit.viable_wait(base, row['waits'][target])
                               for target in condition['missing']),
                       'barrier cannot release this pause; inspect the current results')
            _check(action != 'block' or proof_fields.get('blocked_by'),
                   'block requires blocked_by. ' + work_exit.WARNING)
            _check(action != 'defer' or manual or choice.get('resume_on') or choice.get('resume_barrier'),
                   'defer needs resume_on, resume_barrier or explicit automatic_return=false. ' + work_exit.WARNING)
            if action in ('block', 'drop', 'finish'):
                proof_fields['return_warning'] = work_exit.WARNING
        if action == "finish":
            _check(not row["waits"] and all(not r.get("expected") or r["decision"] or r.get("superseded") or k in keys
                   for k, r in row["results"].items()),
                   "finish needs current evidence: include every undecided expected result and resolve open waits")
            _check(isinstance(checks, list) and len(checks) == len(row["criteria"]) and checks,
                   "one evidence receipt per criterion, in the order of criteria")
            import work_observations
            rules, workspace = work_observations.policy(base, row)
            personal = {}
            for index, check in enumerate(checks, 1):
                _check(isinstance(check, dict) and {"key", "detail"} <= set(check) <= {"key", "detail", "also"}
                       and isinstance(check["key"], str) and isinstance(check["detail"], str)
                       and check["detail"].strip(),
                       f"missing criterion evidence #{index}: key and an explanation are required")
                key = check["key"]
                rule = rules[index-1] if rules else None
                if key.startswith("personal:"):
                    _check(rule and rule["kind"] == "research",
                           f"criterion #{index} does not authorize personal evidence; check the accepted requirements")
                    also = check.get("also")
                    _check(also is None or (isinstance(also, list) and all(
                           isinstance(k, str) and k.startswith("personal:") for k in also)),
                           f"criterion #{index}: also must list personal observation keys or be null")
                    personal[index] = [key] + (also or [])
                    continue
                _check(check.get("also") is None and key in keys,
                       f"missing criterion evidence #{index}: copy an exact key from results, not a criterion number; "
                       "for research use the key returned by observe")
                fact = row["results"][key]["fact"]
                _check(outcomes[key].can_prove_criterion,
                       f"failed evidence cannot prove completion #{index}: need complete success, "
                       "an independent CLEAR, a bound passing report, or an authorized research observation")
                _check(not any(other["fact"]["kind"] == fact["kind"]
                               and other["fact"]["item"] == fact["item"]
                               and other["fact"]["revision"] != fact["revision"]
                               and not other["decision"] and not other.get("superseded")
                               for other in row["results"].values()),
                       "ambiguous artifact revision")
            _check(keys or personal, "finish needs current evidence")
            if rules:
                work_observations.typed_checks(row, rules, checks)
            if personal:
                proof_fields["personal_proofs"] = work_observations.prove(
                    base, row, manager, origin, checks, personal, rules, workspace, ctx=ctx)
        else:
            _check(isinstance(checks, list) and not checks, "checks only apply to finish")
        # Recheck the pinned input/output under the card lock before any edit.
        # A previous delivery acknowledgement cannot vouch for the files now.
        presentations = {}
        for k in keys:
            proof = row["results"][k]["shown"]
            presentations[digest(proof)] = proof
        for proof in presentations.values():
            _check(verify_shown and verify_shown(proof), "cannot verify original presentation")
        if (not row.get("claim") and row.get("report") and action in ("block", "drop", "finish")
                and (row["report"]["delivery"]["state"] == "owed" or choice.get("report_required"))):
            _check(not any(eligible(r) for r in row["results"].values()), "new result awaits presentation")
        # No arbitrary expressions or natural-language wake triggers.
        row["resume_on"] = choice.get("resume_on", "")
        if "resume_barrier" in choice:
            row["resume_barrier"] = proof_fields["resume_barrier"] = choice["resume_barrier"]
        else:
            row.pop("resume_barrier", None)
        if action == "resume":
            _release_paused(row)
        elif action in ("block", "defer", "drop"):
            for item in row["results"].values():
                if not item["muted"] and not item["shown"]:
                    item["muted"] = item["paused"] = True
        for k in keys:
            row["results"][k]["decision"] = origin["call_key"]
        if not any(r["shown"] and not r["decision"] for r in row["results"].values()):
            row.pop("unresolved_since", None)
        # The right to close belongs to this presentation, not merely to
        # whoever happens to have made the last decision on this card.
        claim = row.get("claim")
        if (action in ("block", "defer", "drop", "finish") and claim
                and claim.get("run_id") == origin["run_id"]
                and claim.get("created") and claim.get("proof")
                and not claim.get("stop_requested") and not claim.get("run_unverified")
                and "close_only" not in claim and not row.get("reconciliation")
                and before == "active"):
            import work_closing
            claim["close_only"] = work_closing.seal(
                claim, row["start_seal"], origin, action, row["revision"] + 1)
        proof_fields.update(work_reporting.decision(row, choice, origin, base, ctx, manager))
        row["author_phase"] = CHOICES[action]
        if action in ("drop", "defer", "block") and row.get("claim"):
            row["claim"]["stop_requested"] = True
        return register(base, row, origin, action=action, reason=reason, next_move=move,
                        results=keys, checks=checks, resume_on=row["resume_on"],
                        evidence_scope="authored decision only", **proof_fields)


def wait_effect(row, keys, *, target=None):
    """Receipt at this revision, not authority to dispatch or change a pause."""
    items = [row["results"][k] for k in keys]
    if any(i.get("shown") or i.get("settled") or i.get("decision") for i in items):
        return dict(wake_armed=False, wake_state="already_presented",
                    wake_note="Этот результат уже показан. Повторного возврата не будет.")
    if any(i.get("quiet") for i in items):
        return dict(wake_armed=False, wake_state="quiet",
                    wake_note="Тихий результат. Даже снятие паузы не вызовет автоматического возврата по нему.")
    if row["author_phase"] in PAUSED:
        if (row["author_phase"] == "deferred" and target and target == row.get("resume_on")
                and target in row["waits"]):
            return dict(wake_armed=True, wake_state="conditional",
                        wake_note="Уже выбранное условие resume_on сохранено. Отмена не снимет паузу.")
        return dict(wake_armed=False, wake_state="paused",
                    wake_note="Ожидание сохранено, но этот результат сам не разбудит: пауза и её условия не изменены. "
                              "Если пора продолжить, сверь coding_session(action=status, task_id=root_id), "
                              "затем напрямую coding_session(action=work, task_id=root_id, "
                              "work={action:resume, revision:текущая, reason:…, next_move:…}). "
                              "Не ставь ожидание повторно.")
    if set(keys).intersection(claim_keys(row.get("claim"))):
        return dict(wake_armed=False, wake_state="reserved",
                    wake_note="Результат уже закреплён за ходом. Второй возврат не создан.")
    ready = bool(items) and all(eligible(i) for i in items)
    return dict(wake_armed=True, wake_state="ready" if ready else "waiting",
                wake_note="Подписка на результат, не подтверждение показа. Допуск проверяется перед ходом.")


def wait(base, fact, execution, ctx, *, goal, available, manager=None):
    """A named wait, not another timer. It cannot silently unpause a project."""
    _check(enabled() and fact.get("verified"), "unverified wait")
    args = (execution or {}).get("args") or {}
    origin = _identity(execution, ctx, "remind_self", args)
    _check(args.get("after_forge_task") == fact["task_id"]
           and args.get("after_forge_agent") == fact["agent_id"]
           and args.get("goal") == goal and args.get("kind") in ("wake", "window")
           and not any(args.get(k) for k in ("work_id", "when", "after_run", "target"))
           and args.get("after_forge_members") is None
           and args.get("focus_note_id") is None, "different reminder")
    root = fact["root"]
    with work_store._Lock(_location(base, root)):
        row = read(base, root)
        _check(row and admit(row, ctx), "no selected work")
        old = _call(row, origin)
        if old:
            return old
        _check(not row["claim"] or (row["claim"]["run_id"] == ctx.run_id and "close_only" not in row["claim"]),
               "another run owns this work or the decision is closing")
        _check(row["phase"] != "reporting", "settle the report before registering another wait")
        _check(row["author_phase"] not in CLOSED and not row.get("reconciliation"), "work is on hold")
        _check(available, "Forge event route disabled, no return registered")
        import work_reporting
        work_reporting.require_release(row)
        # The initial lookup routed the call; it preceded the card lock. A
        # critic subscribes to the entire assignment, not just its own pair.
        from core import events
        import tasks
        fresh = work_receipts.lookup(base, fact["task_id"], fact["agent_id"])
        _check(fresh["verified"] and work_receipts.matches_target(fact, fresh), "wait assignment changed")
        _check(barrier.available(fresh, tasks.selected_forge_pairs()),
               "existing named return already owns this result")
        try:
            seal = _verified(task(base, root))["seal"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise Conflict("work link unavailable, no return registered") from exc
        _check(seal == row["start_seal"], "work link changed")
        _check(enabled() and events.enabled(), "Forge event route disabled, no return registered")
        fact = fresh
        target = fact["target"]
        _check(target not in (row.get("return_barrier") or {}).get("targets", ()),
               "target belongs to an all barrier")
        existing = row["waits"].get(target)
        _check(not existing or work_receipts.matches_target(existing, fact), "wait assignment changed")
        arrived = [k for k, r in row["results"].items()
                   if r["fact"]["target"] == target and not r.get("superseded") and not r.get("report_for")]
        _check(len(arrived) <= 1, "ambiguous result, reconcile first")
        if not arrived:
            row["waits"][target] = dict(fact, wait_goal=_text(goal))
        else:
            item = row["results"][arrived[0]]
            _check(work_receipts.matches_target(fact, item["fact"]), "review membership changed")
            # A previous transport ack while unexpected does not imply a showing.
            if not item["decision"]:
                # The model may be asking in its very reply to a direct poll.
                # Check only this result, after replay and before promising a wake.
                if (item.get("polls") and not item["shown"] and not item.get("settled")
                        and arrived[0] not in claim_keys(row.get("claim"))):
                    import work_return
                    try:
                        work_return._record_poll(base, row, arrived[0], manager or run_manager.RunManager(base))
                    except (OSError, KeyError, ValueError, TypeError, run_manager.RunError) as exc:
                        raise Conflict("cannot verify previous poll; no new wait registered") from exc
                    _check(not row.get("reconciliation"), "poll evidence needs reconciliation")
                item.update(expected=True, wait_goal=_text(goal))
                paused = row["author_phase"] in PAUSED
                item.update(paused=paused, muted=bool(item.get("quiet") or paused))
        return register(base, row, origin, action="wait", reason=row["reason"],
                        next_move=row["next_move"], wait_goal=_text(goal),
                        target=target, route="forge_event", already_received=arrived,
                        timer_created=False, **wait_effect(row, arrived, target=target))


def closing(row):
    # An unreported close is sealed to one exact revision. Report-bearing
    # decisions instead require new facts to invalidate a stale outgoing draft.
    seal = (row.get("claim") or {}).get("close_only")
    return bool(seal and seal["revision"] != (row.get("report") or {}).get("decision_revision"))


def observe(base, fact, *, publication="", wake="", quiet=False, inline=None):
    """Same key via poll / event / repair has one effect. Never accept an unproven signal."""
    outcome = Outcome.read(fact)
    _check(enabled() and outcome.can_finish_wait, "unverified result")
    root, key = fact["root"], fact["key"]
    quiet = bool(quiet or fact.get("quiet"))
    with work_store._Lock(_location(base, root)):
        row = read(base, root)
        _check(enabled() and row, "unlinked result")
        if closing(row) and not (quiet and key in claim_keys(row["claim"])):
            return None  # Leave the publication or open wait for a later pass.
        polled = bool(inline)
        if barrier.withhold_poll(row, fact, inline):
            # Preserve arrival and release semantics under this same lock. No
            # standalone poll proof may supersede the group's presentation.
            inline = None
        old = row["results"].get(key)
        if old:
            # Delivery order must not decide whether a cancellation or a
            # result already reported inline gets another turn.
            if fact["kind"] == "review" and not old["fact"].get("executions"):
                old["fact"] = fact
                _save(base, row, "verified_legacy_review", result=key)
            if quiet and not old.get("quiet"):
                old["quiet"] = old["muted"] = True
                barrier.mute_group(row, old)
                claim = row.get("claim")
                if claim and key in claim["keys"] and not claim.get("presented"):
                    # Let capture check that a run was never created before
                    # releasing the reservation. Other results remain eligible.
                    claim["stop_requested"] = True
                _save(base, row, "quiet", result=key)
            # Even a settled result can enter another request via an explicit
            # read. Keep that origin for admission, preserving its first proof.
            if inline and inline not in old.setdefault("polls", []):
                old["polls"].append(inline)
                _save(base, row, "poll", result=key, inline=inline)
            if publication and publication not in old["publications"]:
                old["publications"][publication] = wake
                _save(base, row, "republication", result=key, publication=publication)
            return old
        prior = [(k, v) for k, v in row["results"].items()
                 if v["fact"]["target"] == fact["target"] and not v.get("superseded")]
        wait = row["waits"].get(fact["target"])
        if wait and not work_receipts.matches_target(wait, fact):
            raise AssignmentChanged("wait belongs to another assignment")
        row["waits"].pop(fact["target"], None)
        report_for = ""
        if fact["kind"] == "verify" and not row.get("reconciliation"):
            # A concurrent poll may already have recorded the very same exit.
            if fact["status"] == "passed_unbound":
                for _, item in prior:
                    full = item["fact"]
                    if (full["status"] == "passed" and full.get("terminal_sha") == fact["result_sha"]
                            and work_receipts.matches_target(fact, full)):
                        return item
            if polled and fact["status"] == "passed" and len(prior) == 1:
                old_key, previous = prior[0]
                early = previous["fact"]
                if (early["status"] == "passed_unbound" and fact.get("terminal_sha") == early["result_sha"]
                        and work_receipts.matches_target(early, fact)):
                    if previous["shown"]:
                        # Keep the original presentation. This report needs its own input receipt.
                        report_for = old_key
                    elif replaceable(row, old_key):
                        supersede(row, previous, key)
                        if previous.get("expected"):
                            wait = previous
                    else:
                        raise Conflict("completion is reserved; poll after presentation")
                    prior = []
        if len(prior) == 1 and fact["kind"] == "review":
            old_key, previous = prior[0]
            if (replaceable(row, old_key) and not row.get("reconciliation")
                    and work_receipts.matches_target(previous["fact"], fact)
                    and work_receipts.refines(base, previous["fact"], fact)):
                supersede(row, previous, key)
                if previous.get("expected"):
                    wait = previous
                prior = []
        conflict = bool(prior)
        if conflict:
            hold(row, "conflicting outcomes for the same target", [key] + [k for k, _ in prior])
        expected = wait is not None
        via_condition = expected and not conflict and satisfy_condition(row, fact)
        paused = expected and row["author_phase"] in PAUSED
        muted = not expected or quiet or row["author_phase"] != "active"
        item = dict(fact=fact, wait_goal=(wait or {}).get("wait_goal", ""),
                    expected=expected, quiet=quiet, via_condition=via_condition,
                    paused=paused, publications={publication: wake} if publication else {},
                    polls=[inline] if inline else [], muted=muted, decision="", shown=None)
        if (wait or {}).get("barrier_id"):
            item.update(barrier_id=wait["barrier_id"], muted=True)
        if report_for:
            item["report_for"] = report_for
        row["results"][key] = item
        if item.get("barrier_id"):
            barrier.refresh(base, row)
        _save(base, row, "result", result=key, conflict=conflict, muted=item["muted"],
              expected=expected, resumed=bool(via_condition or item.get("via_barrier")))
        return item
