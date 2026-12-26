"""Local proof for a linked turn's last, native end_turn.

This module never starts a tool, changes a card or delivers a message.
The caller holds the linked card lock while examining the evidence.
"""
from __future__ import annotations

import hashlib
import json

import tool_offerings


def linked(ctx):
    return (getattr(ctx, "kind", None) == "task_window"
            and (getattr(ctx, "goal", "") or "").startswith("forge-event: code-"))


def _digest(value):
    return hashlib.sha256(tool_offerings.canonical_json(value).encode()).hexdigest()


def seal(claim, start_seal, origin, action, revision):
    # The stop bit is checked separately, including its type. Only the
    # decision writer may mint this stamp, before setting its own stop.
    identity = {k: v for k, v in claim.items() if k not in ("stop_requested", "close_only")}
    return dict(schema="praxis.linked-close.v1", revision=revision, action=action,
                call_key=origin["call_key"],
                sha256=_digest([identity, start_seal, origin, action, revision]))


def native_request(blocks, tools):
    """Return a direct singleton end_turn, or None for a non-closing batch.

    Validate the original batch *before* pointer expansion or any sibling
    execution. The ordinary handler, not this parser, decides the outcome.
    """
    if not isinstance(blocks, (list, tuple)):
        raise ValueError("linked response lacks its original blocks")
    calls = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
    for b in calls:
        raw = b.get("input")
        if (b.get("name") == "call" and isinstance(raw, dict)
                and tool_offerings.pointer_target(raw) == "end_turn"):
            raise ValueError("linked end_turn must be native, not call")
    ends = [b for b in calls if b.get("name") == "end_turn"]
    if not ends:
        return None
    if len(calls) != 1 or any(not isinstance(b, dict) or b.get("type") == "tool_use_fragment"
                              for b in blocks):
        raise ValueError("linked end_turn must be the only operation")
    if "end_turn" not in tool_offerings.local_function_names(tools):
        raise ValueError("native end_turn was not offered")
    block = ends[0]
    cid, raw = block.get("id"), block.get("input")
    if (not isinstance(cid, str) or not cid.strip() or not isinstance(raw, dict)
            or not set(raw) <= {"outcome", "note"}
            or any(v is not None and not isinstance(v, str) for v in raw.values())):
        raise ValueError("malformed native end_turn")
    return dict(id=cid, raw=dict(raw), args=tool_offerings.dispatch_input("end_turn", raw))


def execution_request(execution, current, name, args):
    """A dispatched name, without the original direct request, is not authority."""
    request = execution.get("_linked_end")
    if (name != "end_turn" or not isinstance(request, dict)
            or execution.get("tool") != name or execution.get("run_id") != current.run_id
            or execution.get("call_id") != request.get("id") or execution.get("replay")
            or execution.get("model_request") != {"tool": name, "args": request.get("raw")}
            or execution.get("args") != args or request.get("args") != args):
        return None
    return request


def report_tail(row, revision, keys, *, archived=None, withdraw=False):
    """No new decision or fact may authorize a stale dispatch. Withdrawal never sends."""
    import work_lifecycle as work
    for event in row["history"][revision:]:
        action = event["action"]
        if action == "report":
            continue
        if archived and action in ("run_done", "run_ended_after_response") and event.get("claim") == archived:
            continue
        key = event.get("result")
        item = row["results"].get(key)
        if action == "republication" and key in keys and event["publication"] in item["publications"]:
            continue
        if action == "poll" and key in keys and event.get("inline") in item.get("polls", []):
            continue
        if action == "wait" and work._authored(row, event, "remind_self"):
            # A previously recorded repeat wait for an already decided fact
            # did not add a timer or change any evidence. Never credit another target.
            receipt = row["calls"][event["origin"]["call_key"]]["receipt"]
            found = event.get("already_received")
            if (found and len(found) == 1 and found == receipt.get("already_received")
                    and receipt.get("timer_created") is False and found[0] in keys
                    and row["results"][found[0]].get("decision")
                    and row["results"][found[0]]["fact"]["target"] == event["target"]):
                continue
        if withdraw and action in ("result", "quiet", "republication", "poll", "poll_shown", "poll_input") and item:
            continue
        return False
    return True


def owner(base, row, claim, ctx, manager, *, archived=False, withdraw=False):
    import work_lifecycle as work
    import work_return
    last = work.last_decision(row) or {}
    action = last.get("action")
    revision = last.get("revision")
    work._check(action in ("block", "defer", "drop", "finish")
                and type(revision) is int and (revision == row["revision"] or (
                    (row.get("report") or {}).get("decision_revision") == revision
                    and report_tail(row, revision, work.claim_keys(claim),
                                    archived=claim if archived else None, withdraw=withdraw)))
                and type(claim.get("version")) is int and revision > claim["version"]
                and row["author_phase"] == work.CHOICES[action]
                and row["phase"] in (row["author_phase"], "reporting")
                and not row.get("reconciliation") and not claim.get("run_unverified")
                and claim.get("created") is True and claim.get("proof")
                and claim.get("presented") == claim["keys"] and claim["keys"]
                and claim.get("stop_requested", False) is (action != "finish")
                and linked(ctx) and ctx.scope == "owner" and ctx.principal_id == "praxis:self"
                and not ctx.origin_chat_id and not ctx.delivery_chat_id,
                "linked return paused")
    entry = row["history"][revision - 1]
    origin = entry["origin"]
    work._check(origin["run_id"] == ctx.run_id == claim["run_id"]
                and entry["author_phase"] == row["author_phase"]
                and entry["phase"] == ("reporting" if entry.get("report_required") else row["author_phase"])
                and claim.get("close_only") == seal(
                    claim, row["start_seal"], origin, action, revision),
                "linked closing decision changed")
    def still_held(item):
        return (not any(item.get(flag) for flag in ("muted", "quiet", "superseded"))
                and (item.get("settled") == claim["run_id"] if archived else not item.get("settled")))

    bundle = json.loads(claim["bundle"])
    work._check(bundle["revision_at_claim"] == claim["version"]
                and bundle["root"] == row["root_id"] and bundle["work_id"] == row["id"]
                and bundle["run_id"] == ctx.run_id and bundle["keys"] == claim["keys"]
                and all(row["results"][key].get("shown") == claim["proof"]
                        and still_held(row["results"][key])
                        for key in claim["keys"]), "linked presentation changed")
    receipt = row["calls"][origin["call_key"]]["receipt"]
    # A result that joined this run later keeps the proof of its own supplement
    # call, never the first bundle's, and a quiet or muted one revokes the close.
    supplemented = {key: s for s in work_return._supplements(claim) for key in s["keys"]}
    work._check(all(receipt.get(k) == entry.get(k) for k in
                    ("results", "checks", "personal_proofs", "resume_on", "resume_barrier"))
                and all(row["results"][k].get("decision") == origin["call_key"]
                        and not row["results"][k].get("superseded")
                        and work_return.presentation_valid(manager, row, k)
                        and (k not in supplemented or still_held(row["results"][k]))
                        for k in entry["results"]), "linked decision evidence changed")
    check_criteria(base, row, manager, entry)
    return entry


def check_criteria(base, row, manager, entry):
    import work_lifecycle as work
    if entry["action"] == "finish" and row.get("requirements"):
        import work_observations
        rules, _ = work_observations.policy(base, row)
        work_observations.typed_checks(row, rules, entry['checks'])
    if entry.get("personal_proofs"):
        import work_observations
        work._check(work_observations.recheck(base, row, manager, entry),
                    "personal observation changed")


def _events(journal, kind, cid):
    return [e for e in journal if e["kind"] == kind and e.get("call_id") == cid]


def _pair(manager, rid, event, journal):
    import run_resume
    return run_resume._model_pair(manager, rid, event, journal,
                                  max_result_bytes=64 * 1024 * 1024)


def _result(manager, rid, event, name, cid):
    import run_resume
    import work_lifecycle as work
    ref = event["result"]
    work._check(event.get("name") == name and ref.get("call_id") == cid,
                "linked closing ResultRef belongs to a different tool")
    return run_resume.read_full_result_bytes(manager, rid, ref)


def _decision_result(manager, row, entry, journal):
    """Prove the direct decision and the later full receipt, not a phrase in chat."""
    import work_lifecycle as work
    import work_bridge
    origin = entry["origin"]
    rid, cid = origin["run_id"], origin["call_id"]
    starts = _events(journal, "tool_started", cid)
    results = _events(journal, "tool_result", cid)
    work._check(len(starts) == len(results) == 1
                and starts[0].get("tool") == "coding_session"
                and starts[0]["seq"] < results[0]["seq"],
                "decision tool has no unique completed invocation")
    start, result = starts[0], results[0]
    if entry.get("report_required") and entry["action"] in {"finish", "drop", "block"}:
        import work_reporting
        work._check(start.get("idempotency_key") == work_reporting.decision_key(rid, cid)
                    and start.get("side_effect") is True and start.get("idempotent") is True,
                    "decision start no longer bound to its receipt")
    output = next((e for e in reversed(journal)
                   if e["kind"] == "model_output" and e["seq"] < start["seq"]), None)
    work._check(output, "decision lacks original model output")
    _, answer = _pair(manager, rid, output, journal)
    args = start["args"]
    block = work_bridge.direct_block(answer, cid, "coding_session", args)
    work._check(answer["stop_reason"] == "tool_use" and block
                and args.get("action") == "work" and args.get("task_id") == row["root_id"]
                and (args.get("work") or {}).get("action") == entry["action"]
                and (args.get("work") or {}).get("revision") == entry["revision"] - 1
                and origin.get("request_sha256") == work.digest(
                    dict(tool="coding_session", args=block["input"])),
                "decision not bound to direct model request")
    receipt = row["calls"][origin["call_key"]]["receipt"]
    raw = _result(manager, rid, result, "coding_session", cid)
    work._check(work.digest(json.loads(raw)) == work.digest(receipt),
                "decision ResultRef differs from card")
    return output, result


def examine(manager, row, claim, journal, *, entry=None, closing=None,
            started=False, plan=None, landing=False, control=False):
    """Check durable evidence for intent, execution, resume or terminal landing.

    Returns the accepted closing word only after a matching tool_result.
    A pending start is allowed; an outstanding call is never replayed here.
    """
    import run_resume
    import work_lifecycle as work
    import work_return
    rid = claim["run_id"]
    status = manager.status(rid)
    pending = status["outstanding_call_ids"]
    work._check(not status["unknown_result_call_ids"] and not status["conflicting_start_call_ids"]
                and pending == ([closing["id"]] if closing and started else [])
                and not any(e["kind"] == "tool_uncertain_error"
                            or (e["kind"] == "tool_result"
                                and (e.get("metadata") or {}).get("outcome") == "in_doubt")
                            for e in journal), "linked tool outcome is uncertain")
    output = next((e for e in reversed(journal) if e["kind"] == "model_output"), None)
    work._check(output, "linked closing request lacks model output")
    model_input, answer = _pair(manager, rid, output, journal)
    work._check(work_return._proof(manager, manager.path(rid), claim, preparing=output["call_id"])
                and work_return._exact_bundle(model_input["messages"], claim),
                "linked closing model input changed")
    if plan is not None:
        work._check(plan.run_id == rid and not plan.outbound
                    and plan.kind in {"replay_model_tool_response", "continue_checkpoint",
                                      "authored_output"},
                    "linked closing recovery cannot deliver or land other controls")
        if plan.model_output is not None:
            work._check(work.digest(plan.model_output) == work.digest(answer)
                        and work.digest(plan.model_input) == work.digest(model_input),
                        "linked closing resume plan changed")
    if control:
        # Use the same dispatch reconstruction as durable replay. A task_control
        # on the decision batch is never its own post-decision closing response.
        work._check(entry is None and answer["stop_reason"] == "tool_use",
                    "linked control lacks a separate tool response")
        calls, outbound = run_resume._tool_calls_for_output(
            manager, rid, output, answer, journal, model_input, {},
            max_result_bytes=64 * 1024 * 1024, outbound_roots=())
        work._check(not outbound and all(c.state == "completed" for c in calls),
                    "linked control batch is incomplete")
        accepted = None
        for call in calls:
            if call.name != "task_control":
                continue
            result, = _events(journal, "tool_result", call.call_id)
            metadata = result.get("metadata")
            if run_resume._inert_closing_refusal(metadata):
                continue
            accepted = run_resume.accepted_closing_word(call.name, call.input, metadata)
            work._check(accepted and not metadata.get("pending_hand"),
                        "linked control lacks a matching acceptance")
        return {"task_control": accepted} if accepted else None
    if entry is not None and (plan is not None or answer["stop_reason"] == "tool_use" or row.get("report")):
        decision_output, result = _decision_result(manager, row, entry, journal)
        if output["seq"] == decision_output["seq"]:
            work._check(plan is not None and not closing and not landing
                        and all(call.state == "completed" or (
                            (call.state == "pending_start" or (entry.get("report_required")
                             and call.state == "outstanding" and not pending))
                            and call.name == "coding_session"
                            and call.call_id == entry["origin"]["call_id"]
                            and work.digest(call.input) == work.digest(
                                _events(journal, "tool_started", call.call_id)[0]["args"]))
                            for call in plan.tool_calls),
                        "decision batch has unfinished siblings")
            return None
        original_input = _events(journal, "model_input", output["call_id"])
        work._check(len(original_input) == 1 and result["seq"] < original_input[0]["seq"],
                    "end_turn is not a later response to this decision")
    if entry and entry["action"] != "defer":
        import work_reporting
        if (plan is not None and plan.kind == "continue_checkpoint" and plan.model_output
                and not plan.tool_calls and not landing and not closing and entry.get("report_required")):
            recovery = work_reporting.recover_correction(row["report"], model_input, answer, journal)
            work._check(recovery, "unconfirmed premature close")
            return recovery
        work._check(not work_reporting.pending(row), "report acceptance required before closing")
        work_reporting.confirm_closed(manager, row, journal, entry)
    try:
        native = native_request(answer["blocks"], model_input["tools"])
    except ValueError as exc:
        raise work.Conflict(str(exc)) from exc
    if not native:
        # Legacy, text-closing turns remain text-closing. A replay of a
        # completed decision may still need one model call to request end_turn.
        import work_loop
        work._check(not closing and answer["stop_reason"] == "end_turn"
                    and not work_loop.reply_hand_enabled()
                    and not any(b.get("type") in ("tool_use", "tool_use_fragment") for b in answer["blocks"])
                    and "end_turn" not in tool_offerings.local_function_names(model_input["tools"]),
                    "only native end_turn may follow this decision")
        return {"legacy_text": True}
    work._check(answer["stop_reason"] == "tool_use"
                and (closing is None or work.digest(native) == work.digest(closing)),
                "linked closing invocation differs from model output")
    cid, args = native["id"], native["args"]
    starts = _events(journal, "tool_started", cid)
    results = _events(journal, "tool_result", cid)
    work._check(not any(e["kind"] in {"hand_requested", "tool_started"}
                        and e["seq"] > output["seq"]
                        and (e["kind"] != "tool_started" or e.get("call_id") != cid)
                        for e in journal), "another operation accompanied end_turn")
    if plan is not None:
        calls = plan.tool_calls
        work._check(len(calls) == 1 and calls[0].name == "end_turn"
                    and calls[0].call_id == cid and calls[0].input == args
                    and calls[0].state in ("pending_start", "completed"),
                    "linked closing resume is not a native singleton")
    if not starts:
        work._check(not results and not started and not landing
                    and (closing is not None or (plan and plan.kind == "replay_model_tool_response"
                                                 and plan.tool_calls[0].state == "pending_start")),
                    "missing linked end_turn intent")
        return None
    work._check(len(starts) == 1 and starts[0]["seq"] > output["seq"]
                and starts[0].get("tool") == "end_turn" and starts[0].get("args") == args,
                "linked end_turn intent differs from model output")
    if closing is not None:
        work._check(started and not results, "end_turn already started or completed")
        return None
    work._check(len(results) == 1 and results[0]["seq"] > starts[0]["seq"],
                "an already started end_turn without a ResultRef cannot be repeated")
    result = results[0]
    _result(manager, rid, result, "end_turn", cid)
    metadata = result.get("metadata")
    word = run_resume.accepted_closing_word("end_turn", args, metadata)
    if word is None:
        work._check(not landing and run_resume._inert_closing_refusal(metadata),
                    "end_turn lacks an accepted closing receipt")
    else:
        work._check(metadata.get("outbound") == [] and not metadata.get("pending_hand"),
                    "closing receipt cannot own media or a pending hand")
    checkpoint = next((e for e in reversed(journal) if e["kind"] == "run_checkpoint"), None)
    if checkpoint and checkpoint["seq"] > output["seq"]:
        work._check(checkpoint["seq"] > result["seq"], "checkpoint predates closing result")
        saved = run_resume.read_full_json_result(manager, rid, checkpoint["result"])
        run_resume.validate_checkpoint(saved)
        state = saved.get("work_loop") or {}
        slots = run_resume.hourly_closing_slots([("end_turn", word)] if word else [])
        work._check(not saved.get("outbound") and not state.get("control")
                    and state.get("finished") is slots["finished"]
                    and state.get("finish_note", "") == slots["finish_note"]
                    and work_return._exact_bundle(saved["messages"], claim),
                    "checkpoint contradicts the end_turn receipt")
        work_return._checkpoint_supplements(saved, journal, claim, checkpoint["seq"])
    return word
