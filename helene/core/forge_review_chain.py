"""Replay one registered critic, never a union of review-reads.json flags."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

import forge_runtime as runtime
import forge_wire
from forge_outcome import critic_object
import forge_review_windows as w


def _payload(directory, ref, raw):
    data = raw(runtime._payload_path(directory, ref["sha256"]))
    w.require(ref.get("encoding") == "utf-8" and type(ref.get("size_bytes")) is int
              and len(data) == ref["size_bytes"] and w.sha(data) == ref["sha256"],
              "missing or changed review payload")
    return data.decode("utf-8")


def check_pair(directory, state, original, answer, n, messages, *, raw=None):
    p = state["review_policy"]
    binding = state.get("provider_binding") or {}
    if binding.get("schema") == 2:
        w.require(runtime.response_matches_route(state, answer)
                  and binding.get("model") == p["model"]
                  and (p["method"] == forge_wire.EDITION_METHOD or binding["protocol"] == "openai"),
                  "review slot, protocol or model changed")
    else:
        w.require(p["method"] != forge_wire.EDITION_METHOD
                  and binding == {"framework": "openai", "model": p["model"]}
                  and all(answer.get(k) == v for k, v in binding.items()), "legacy review route changed")
    expected = dict(system=state["system"], tools=w.offered(messages), policy=p, messages=messages,
                    task=state["task_id"], unit=state["unit_id"], iteration=n,
                    generation=original["generation"], attempt=0, route=state["route_identity"])
    w.require(w.same(expected, original) and w.same(state.get("provider_binding"), binding)
              and type(p["limit"]) is int and type(p["reserve"]) is int
              and 0 < p["reserve"] < p["limit"] <= forge_wire.REVIEW_LIMIT
              and p["limit"] == min(forge_wire.REVIEW_LIMIT, p["route_limit"])
              and p["method"] in (*forge_wire.METHODS, forge_wire.EDITION_METHOD), "review input or route mismatch")
    obs = answer["provider_observation"]
    forge_wire.check_receipt(directory, p, obs, original, raw=raw)
    forge_wire.check_usage(p, answer.get("usage"), obs["review_wire"])


def _lines(data):
    w.require(data.endswith(b"\n"), "torn review journal")
    return [critic_object(line) for line in data.split(b"\n")[:-1]]


def _history(directory, state, raw):
    events = raw(directory / "events.jsonl")
    rows = _lines(events)
    seq = state["event_seq"]
    w.require(type(seq) is int and 0 < seq <= len(rows), "review event prefix absent")
    lines = events.split(b"\n")
    prefix = b"\n".join(lines[:seq]) + b"\n"
    w.require(w.sha(prefix) == state["event_sha256"], "review journal prefix changed")
    starts, results, generations = [], {}, []
    for i, row in enumerate(rows, 1):
        w.require(type(row["seq"]) is int and row["seq"] == i, "review journal sequence changed")
        kind, generation = row["kind"], row["generation"]
        if kind == "generation_started":
            w.require(isinstance(generation, str) and re.fullmatch("[a-f0-9]{32}", generation)
                      and generation not in generations and not row.get("continued_from"),
                      "invalid review generation")
            if generations:
                parent = critic_object(_payload(directory, row["review_parent"], raw))
                w.require(parent["generation"] == generations[-1]
                          and parent["request_sha256"] == state["request_sha256"]
                          and parent["unit_id"] == state["unit_id"]
                          and parent["task_id"] == state["task_id"]
                          and w.same(parent["review_policy"], state["review_policy"])
                          and parent["route_identity"] == state["route_identity"]
                          and w.same(parent["review_steps"], state["review_steps"][:len(parent["review_steps"])]),
                          "review generation is not a continuation of the same critic")
            else:
                w.require("review_parent" not in row, "unbound first review generation")
            generations.append(generation)
        w.require(generations and generation == generations[-1], "review generation changed")
        if kind == "model_start":
            w.require(row["iteration"] == len(starts) + 1 and row.get("summary") is False
                      and row["attempt"] == 0, "ambiguous review admission")
            starts.append(row)
        elif kind == "model_result":
            n = row["iteration"]
            w.require(starts and n == len(starts) and n not in results and row.get("summary") is False
                      and row["attempt"] == 0 and starts[-1]["generation"] == generation,
                      "ambiguous review response")
            results[n] = row
        elif kind not in {"generation_started", "result_published"}:
            raise ValueError("unresolved review execution event")
    w.require(generations[-1] == state["generation"], "review checkpoint generation mismatch")
    if not starts:
        return starts, results, {}
    usage = _lines(raw(directory.parents[1] / "usage-ledger.jsonl"))
    ledger = {}
    for row in usage:
        if row.get("unit_id") != state["unit_id"]:
            continue
        w.require(row["task_id"] == state["task_id"] and row["generation"] in generations
                  and row.get("attempt") == 0 and row["kind"] in {"model_start", "model_result"}
                  and not row.get("retry_recovery"), "unknown review attempt")
        key = (row["generation"], row["call_id"], row["kind"])
        w.require(key not in ledger, "duplicate review usage event")
        ledger[key] = row
    w.require(len(ledger) == 2 * len(starts), "review has unmatched model attempts")
    return starts, results, ledger


def replay(directory, subject, request, state, *, raw=Path.read_bytes):
    directory = Path(directory)
    pending = state["next_boundary"] == "model_received"
    steps = state["review_steps"]
    protocol = state["review_book"]["protocol"]
    expected = w.initial(request, subject, state["review_policy"], protocol,
                         language=state.get("frame_language", "en"))
    w.require(request.get("role") == "reviewer" and not request.get("continuation_source")
              and not request.get("source_update") and not request.get("parent_unit_id")
              and directory.name == state["unit_id"] == request["id"]
              and directory.parents[1].name == state["task_id"] == request["task_id"]
              and runtime.request_identity(request) == state["request_sha256"]
              and w.same(state["tools"], w.tools_for(protocol)) and state["system"] == expected["system"]
              and w.same(state["call_options"], {"max_tokens": state["review_policy"]["reserve"]})
              and type(steps) is list and type(state["iteration"]) is int
              and state["iteration"] == len(steps) + int(pending)
              and state["iteration"] <= state["max_iters"] and not state.get("model_recovery"),
              "review assignment, protocol or iteration changed")
    starts, results, ledger = _history(directory, state, raw)
    w.require(len(starts) == state["iteration"], "review steps differ from admissions")
    book, messages = expected["review_book"], expected["messages"]
    source = w.Source(request["root"], subject, request["self_review"]["subject_sha256"], raw=raw, cache=True)
    trace = iter(state["trace"])
    final = None
    for n, start in enumerate(starts, 1):
        if n > len(steps):
            w.require(pending and state["received_model"]["summary"] is False, "unbound pending answer")
            step = dict(input=state["review_input_ref"], output=state["received_model"]["output_ref"])
        else:
            step = steps[n-1]
        generation = start["generation"]
        original = critic_object(_payload(directory, step["input"], raw))
        answer = critic_object(_payload(directory, step["output"], raw))
        observed = results.get(n)
        sent = ledger[(generation, f"{n}:model", "model_start")]
        usage = ledger[(generation, f"{n}:model", "model_result")]
        w.require(sent.get("event_id") and usage.get("event_id")
                  and start["review_input_ref"] == step["input"] and generation == original["generation"]
                  and usage["response_ref"] == step["output"]
                  and usage["model"] == answer["model"] and usage["framework"] == answer["framework"]
                  and w.same(usage.get("usage"), answer.get("usage")), "review input/response binding failed")
        if observed is not None:
            w.require(observed["output_ref"] == step["output"]
                      and observed["usage_event_id"] == usage["event_id"]
                      and observed["model"] == answer["model"], "review response event mismatch")
        else:
            # R16 may recover after the durable usage receipt but before the model_result event.
            w.require(generation != state["generation"] or pending, "review result event missing")
        check_pair(directory, state, original, answer, n, messages, raw=raw)
        w.require(final is None and (book["no_progress"] < w.NO_PROGRESS or w.at_stall_verdict(book)),
                  "review continued past its boundary")
        if n > len(steps):
            break
        compact = step.get("compact_retry", False)
        view = step.get('view')
        if protocol == w.CURRENT and step['cap']:
            w.require(type(view) is list and len(view) == 2, 'missing review view')
        else:
            w.require('view' not in step, 'unexpected review view')
        book, messages, cap = w.transition(subject, book, messages, answer, source,
                                            cap=step["cap"], compact=compact, view=view)
        w.require(compact is bool(cap and book.get("compact_retry")), "invalid retry trace selection")
        if not cap:
            final = answer["text"].strip()
            continue
        for call, args, output in w.trace_pairs(messages, rejected=answer if compact else None):
            row = next(trace, None)
            w.require(row and row["iteration"] == n and row["tool"] == call["name"]
                      and row["call_id"] == call["id"]
                      and _payload(directory, row["input_ref"], raw) == args
                      and _payload(directory, row["output_ref"], raw) == output,
                      "review tool transcript differs from the frozen source")
    w.require(next(trace, None) is None and w.same(book, state["review_book"])
              and w.same(messages, state["messages"]) and state.get("reply", "") == (final or "")
              and bool(state.get("stopped_himself")) == (final is not None),
              "review checkpoint differs from answered transcript")
    if starts:
        w.require(state["review_input_ref"] == starts[-1]["review_input_ref"],
                  "last reviewer input is not the committed input")
    if state["next_boundary"] in {"model_ready", "model_received"}:
        w.require(final is None, "cannot reopen a final answer")
    return book, final


def check_resume(directory, request, state):
    import forge_review
    subject = forge_review.validate_snapshot(Path(request["root"]), request["self_review"]["subject_sha256"])
    replay(directory, subject, request, state)


def proof(directory, subject, request, result, result_sha, *, raw):
    directory = Path(directory)
    state = critic_object(raw(directory / "checkpoint.json"))
    boundary = state["next_boundary"]
    w.require(boundary in {"finalize", "settled"}
              and state.get("result_sha256" if boundary == "settled" else "prepared_result_sha256") == result_sha
              and result.get("generation") == state["generation"]
              and result.get("agent_id") == request["id"] and result.get("task_id") == request["task_id"]
              and result.get("complete") is True and result.get("status") == "done"
              and result.get("stop_reason") == state.get("model_stop_reason") == "end_turn"
              and result.get("model") == state["provider_binding"]["model"]
              and result["subject_sha256"] == request["self_review"]["subject_sha256"]
              and all(w.same(result.get(k), v) for k, v in w.stamp(state).items()),
              "review result is not bound to a final checkpoint")
    expected = directory.parents[2] / subject["task_id"] / "reviews" / subject["id"]
    w.require(Path(request["root"]).resolve() == expected.resolve(), "foreign frozen review root")
    book, final = replay(directory, subject, request, state, raw=raw)
    w.require(final and final == result["result"], "review result differs from the final model answer")
    return book


def resume_critic(task, uid, generation, beat):
    """Explicit same-unit continuation under the coordinator's task mutex."""
    import forge_review
    try:
        root, _ = forge_review._record(task["coordinator_task_id"], task["coordinator_review_id"])
        with forge_review.critic_publication_lock(root):
            return _resume_locked(task, uid, generation, beat)
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "refused", "reason": "cannot prove critic publication state"}


def _resume_locked(task, uid, generation, beat):
    import os
    import forge
    import forge_recovery
    import forge_review
    import forge_worker
    from forge_outcome import critic_assignment, critic_version

    tid = task["id"]
    try:
        w.require(isinstance(generation, str) and re.fullmatch("[a-f0-9]{32}", generation),
                  "select the exact critic generation")
        owner, rid = task["coordinator_task_id"], task["coordinator_review_id"]
        root, record = forge_review._record(owner, rid)
        forge_review._require_kind(record, "review")
        w.require(record["review_task_id"] == tid and root == Path(task["root"])
                  and record["subject_sha256"] == task["self_review"]["subject_sha256"]
                  and not os.path.lexists(root / "author-disposition.json"),
                  "review binding changed or already decided")
        w.require(not any(os.path.lexists(root / name) for name in
                          ("critic-publication.json", "completion-events"))
                  and task.get("status") == "active" and (forge.get(owner) or {}).get("status") != "lost",
                  "critic publication started or task lost")
        units = [u for u in record["units"] if u["id"] == uid]
        w.require(len(units) == 1 and units[0]["status"] == "admitted"
                  and units[0].get("assignment_sha256"), "unregistered critic")
        directory = forge_review._critic_path(record, uid)
        request = critic_object((directory / "request.json").read_bytes())
        w.require(critic_assignment(task, request, uid) and request.get("status") == "running"
                  and request.get("supervisor_publication_required") is True
                  and not forge._worker_root_error(task, request), "unbound critic")
        forge._worker_script(task)
        w.require(not any(os.path.lexists(directory / n) for n in
                         ("stop-request.json", "stop.json", "result.json", "resume.json"))
                  and not forge_recovery.read_recovery(directory), "critic stopped, published or claimed")
        if not forge._writer_ended(directory):
            return {"status": "unknown", "reason": "old critic process group exit is unproven"}
        journal = runtime.Journal(directory)
        try:
            info = runtime.continuation_info(directory)
            w.require(info["safe"] and info["generation"] == generation
                      and info["next_boundary"] in {"model_ready", "model_received", "finalize"},
                      "generation changed or critic has an unresolved request")
            data = (directory / "checkpoint.json").read_bytes()
            w.require(w.sha(data) == info["checkpoint_sha256"], "critic checkpoint changed")
            state = runtime._recover_result(directory, critic_object(data))
            critic_version(request, units[0], state)
            w.require(state.get("review_policy")
                      and w.same(forge_wire.policy(forge_worker.llm, request), state["review_policy"])
                      and forge_worker._route_identity(request) == state["route_identity"],
                      "review policy or route changed")
            check_resume(directory, request, state)
            reason = forge._admission_reason(tid) or forge._agent_capacity(tid, request)
            if reason:
                return {"status": "refused", "reason": reason}
            w.require(forge._writer_ended(directory), "critic ownership changed")
            receipt = dict(info, schema=1, authorized=True, old_writer_ended=True, task_control_permits=True,
                           critic_id=uid, review_id=rid, previous_pid=request["supervisor_pid"])
            runtime.atomic_json(directory / "resume.json", receipt)
        finally:
            journal.close()
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, IndexError, AttributeError,
            RecursionError, OverflowError) as exc:
        return {"status": "refused", "reason": "critic continuation refused: " + str(exc)[:240]}

    for key in ("supervisor_pid", "supervisor_started_at", "process_identity"):
        request.pop(key, None)
    try:
        pid = forge._launch_agent_unlocked(tid, directory, request, beat)
    except Exception as exc:
        # Publication could have lost a race with child startup. Never launch twice.
        return {"status": "unknown", "agent_id": uid, "reason": type(exc).__name__}
    return {"status": "running", "agent_id": uid, "previous_generation": generation,
            "supervisor_pid": pid, "boundary": info["next_boundary"]}
