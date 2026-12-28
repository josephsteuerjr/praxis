"""A linked report is one authored decision's delivery, never a general send capability."""
from __future__ import annotations

import copy
import hashlib
import json

from core.secrets import credential_floor
import telegram_outbox
import telegram_topics
import work_lifecycle as work
from work_lifecycle import _check

SCHEMA = "praxis.linked-report.v1"
FINAL = {"finish", "block", "drop"}
PENDING = {"owed", "ready", "queued", "unknown"}
PURPOSE = "tool:linked_report"


class OutboxConflict(work.Conflict):
    """An unrelated intent already occupies the delivery key."""


class BeforeIntent(Exception):
    """The first synchronous attempt was refused before prepare_text was entered."""


def promise(ctx, channel, address, origin):
    _check(ctx.context_snapshot and channel and not channel.unattended_mail
           and address["channel"] == "telegram" and address["chat"] == address["delivery_chat"]
           and address["scope"] in ("owner", "family", "known", "group")
           and type(address["reply_to"]) is int and address["reply_to"] > 0
           and address["reply_to"] in address["messages"]
           and str(int(address["room"])) == address["room"] and int(address["room"]),
           "report needs a durable Telegram conversation and one verified message")
    return dict(required=True, address=copy.deepcopy(address), principal=ctx.principal_id,
                created_run=origin["run_id"], created_call=origin["call_id"], source_revision=1)


def initial(p):
    return dict(schema=SCHEMA, promise=p, draft=None, decision_revision=None, decision_call_key=None,
                delivery=dict(state="owed", idempotency_key=None, run_id=None, call_id=None,
                              receipt=None, error=None))


def state(row):
    return ((row.get("report") or {}).get("delivery") or {}).get("state")


def pending(row):
    return state(row) in PENDING


def text(value, *, stored=False):
    # Preserve readability of an earlier draft without authorizing it for delivery.
    _check(isinstance(value, str) and value.strip() and (stored or "\x00" not in value)
           and len(value.encode("utf-16-le")) <= 7600 and not credential_floor(value),
           "report text refused by outbound checks")
    return value


def key(root, revision, sha):
    return f"linked-report:{root}:{revision}:{sha}"


def draft(row, value):
    _check(state(row) == "owed", "report no longer owed")
    report = row["report"]
    value = text(value)
    sha = hashlib.sha256(value.encode()).hexdigest()
    _check(not report["draft"] or report["draft"]["text"] == value, "report draft conflict")
    report["draft"] = dict(text=value, sha256=sha, decision_revision=report["decision_revision"],
                           decision_call_key=report["decision_call_key"])
    report["delivery"].update(state="ready", idempotency_key=key(row["root_id"], report["decision_revision"], sha))


def require_release(row, manager=None):
    """Under the card lock, retain the projection while either writer can still resume."""
    if state(row) not in ("accepted", "refused"):
        return
    import work_return
    rev = row["report"]["decision_revision"]
    decision = row["history"][rev - 1]
    issued = report_intent(row, rev)
    # A repeated read has its own call id, and even a fully recorded call
    # may still need the old projection to close the run after a restart.
    if manager is None:
        import agent
        manager = agent._runs()
    for rid in dict.fromkeys(e["origin"]["run_id"] for e in (decision, issued)):
        manifest = manager.manifest(rid)
        _check(manifest["status"] in ("done", "failed")
               and not (manifest.get("control") or {}).get("action")
               and (row.get("claim") or {}).get("run_id") != rid,
               "recover the previous report receipt and close its run first")
        work_return._terminal_evidence(manager, {"run_id": rid}, manifest)
        status = manager.status(rid)
        _check(not status["unknown_result_call_ids"] and not status["conflicting_start_call_ids"],
               "previous report journal is inconsistent")


def decision(row, choice, origin, base, ctx, manager):
    """Called only after the normal evidence/criterion checks and under the card lock."""
    action = choice["action"]
    report = row.get("report")
    if "report_required" in choice:
        _check(choice["report_required"] is True and action in FINAL | {"resume"} and report,
               "only an explicitly accepted promise may be confirmed")
    if "report_text" in choice:
        _check(report and action in FINAL, "report text requires an accepted promise and final decision")
    if not report:
        return {}
    _check(not (pending(row) and report["decision_revision"]), "previous report unresolved")
    if (action in {"resume", "defer", "block"} and not row.get("claim")
            and any(item.get("shown") for item in row["results"].values())):
        _check(_pause_context(ctx), "resume or pause shown work in a personal window")
    if not pending(row):
        # An acknowledged (or explicitly declined) obstacle notice closes only
        # this turn's delivery. Keep its exact projection until both WAL owners
        # release it, then resume the *same* promise with no inherited draft.
        if report.get("interim"):
            _check(action == "resume", "resume first; a blocker notice is not a final report")
        elif not choice.get("report_required"):
            _check("report_text" not in choice, "confirm a new report explicitly")
            return {}
        row["report"] = report = initial(report["promise"])
    if action not in FINAL:
        return {}
    claim = row.get("claim") or {}
    fields = {}
    if not claim:
        _check(row["author_phase"] == "active" and private(ctx)
               and not row.get("reconciliation"), "resume this work explicitly in a private window")
        fields["report_basis"] = _later_choice(base, row, manager, ctx, origin, choice)
    else:
        _check(claim.get("close_only") and claim["run_id"] == origin["run_id"],
               "promised final decision needs the owning private return")
        _prior_releases(base, row, manager, choice.get('results', ()), origin['run_id'])
    report.update(decision_revision=row["revision"] + 1, decision_call_key=origin["call_key"])
    if action == "block" and "blocked_by" in choice:
        report["interim"] = True
        fields.update(report_kind="blocker", final_report_due=True)
    if "report_text" in choice:
        draft(row, choice["report_text"])
    return dict(report_required=True, report_state=state(row), reporting="coding_session work.action=report, "
                "revision=decision revision, report_text only if owed. Send before closing.", **fields)


def validate(row):
    report = row.get("report")
    if "reporting_choice" in row:
        _check(row["reporting_choice"] is bool(report), "report differs from accepted choice")
    if report is None:
        _check(not row["history"][0].get("report_snapshot"), "missing report")
        return
    p, d, body = report["promise"], report["delivery"], report["draft"]
    first = row["history"][0]
    origin = first["origin"]
    last = next(e["report_snapshot"] for e in reversed(row["history"]) if "report_snapshot" in e)
    _check(report == last and report["schema"] == SCHEMA and p == first["report_snapshot"]["promise"]
           and p["address"] == row["address"] and p["required"] is True and p["source_revision"] == 1
           and p["created_run"] == row["source_run"] == origin["run_id"]
           and p["created_call"] == origin["call_id"] and state(row) in PENDING | {"accepted", "refused"},
           "invalid report promise or history")
    rev = report["decision_revision"]
    _check(rev is not None or "interim" not in report, "missing blocker decision")
    if rev is not None:
        _check(type(rev) is int and 1 <= rev <= row["revision"], "invalid decision revision")
        entry = row["history"][rev-1]
        _check(entry["action"] in FINAL and work._authored(row, entry, "coding_session")
               and entry["origin"]["call_key"] == report["decision_call_key"]
               and entry["report_required"] is True, "invalid report owner")
        if "interim" in report or "blocked_by" in entry:
            _check(report.get("interim") is True and entry["action"] == "block" and entry.get("blocked_by")
                   and entry.get("report_kind") == "blocker" and entry.get("final_report_due") is True,
                   "inconsistent blocker notice")
    if body:
        _check(state(row) != "owed", "inconsistent draft")
        sha = hashlib.sha256(text(body["text"], stored=True).encode()).hexdigest()
        _check(rev and body["decision_revision"] == rev and body["decision_call_key"] == report["decision_call_key"]
               and body["sha256"] == sha and d["idempotency_key"] == key(row["root_id"], rev, sha),
               "invalid report draft")
    else:
        _check(not d["idempotency_key"] and state(row) in ("owed", "refused"), "missing report draft")
    _check((state(row) == "accepted") == bool(d["receipt"])
           and (state(row) == "refused") == ("cancel_reason" in report)
           and (state(row) != "refused" or (rev and text(report["cancel_reason"], stored=True)))
           and (state(row) in {"queued", "unknown", "accepted"}) == bool(d["run_id"] and d["call_id"])
           and bool(d["run_id"]) == bool(d["call_id"]), "invalid report outcome")


def source(base, row, manager):
    """Rebuild the route from the immutable accepting turn, never the model's arguments."""
    import agent
    p = row["report"]["promise"]
    address = p["address"]
    record = work.task(base, row["root_id"])
    sealed = work._verified(record)
    original = manager.context(row["source_run"])
    channel, _ = agent._load_exact_run_channel(manager, original)
    route = telegram_topics.route_from_conversation_id(original.origin_chat_id)
    _check(sealed.get("promise") == p and sealed["seal"] == row["start_seal"]
           and sealed["address"] == address == row["address"]
           and original.principal_id == p["principal"] == record["run_context"]["principal_id"]
           and original.scope == address["scope"] and not channel.unattended_mail
           and original.origin_chat_id == original.delivery_chat_id == address["chat"]
           and route.peer_id == address["room"] and route.topic_id == address["topic"]
           and list(original.origin_message_ids) == address["messages"]
           and address["reply_to"] in original.origin_message_ids
           and (not channel.origin_message_id or channel.origin_message_id == address["reply_to"])
           and manager.manifest(original.run_id)["status"] == "done",
           "report source unavailable")
    peer = int(route.peer_id)
    if original.scope == "owner":
        _check(channel.owner and channel.is_dm and str(peer) == original.principal_id
               and peer > 0 and not route.topic_id, "owner authority changed")
    elif original.scope == "group":
        _check(not channel.is_dm and peer < 0 and not channel.owner, "group authority changed")
    else:
        _check(channel.is_dm and peer > 0 and str(peer) == original.principal_id and
               ((original.scope == "family" and channel.family and agent.social.is_family(str(peer)))
                or (original.scope == "known" and channel.known and agent.social.category(str(peer)) == "known")),
               "contact authority changed")
    return address


def check_entry(row, entry):
    """A stable key alone is not proof of either intent or delivery."""
    rep = row["report"]
    d, a = rep["delivery"], rep["promise"]["address"]
    expected = dict(key=d["idempotency_key"], kind="text", purpose=PURPOSE,
                    peer_id=int(a["room"]), topic_id=a["topic"], reply_to=a["reply_to"],
                    run_id=d["run_id"], call_id=d["call_id"],
                    random_id=telegram_outbox.stable_random_id(d["idempotency_key"]),
                    payload=dict(text=text(rep["draft"]["text"])))
    _check(entry, "missing report outbox entry")
    if not all(k in entry and entry[k] == v for k, v in expected.items()):
        raise OutboxConflict("report outbox conflict")
    if entry["state"] == "accepted":
        receipt = entry["receipt"]
        _check(receipt["random_id"] == expected["random_id"] and type(receipt["message_id"]) is int
               and receipt["message_id"] > 0, "invalid acceptance")
        return receipt
    return None


def save(row, base, origin=None):
    work._save(base, row, "report", origin=origin, report_state=state(row))


def reconcile(base, entry):
    """Receipt projection only. Also used by startup after a crash or a late acceptance."""
    _check(entry["state"] == "accepted", "unconfirmed report")
    root = entry["key"].split(":")[1]
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        report = row["report"]
        d = report["delivery"]
        if d["idempotency_key"] != entry["key"]:
            return any(s.get("delivery", {}).get("idempotency_key") == entry["key"]
                       and s["delivery"].get("receipt") == entry["receipt"]
                       for s in (e.get("report_snapshot", {}) for e in row["history"]))
        receipt = check_entry(row, entry)
        if state(row) == "accepted":
            return d["receipt"] == receipt
        _check(state(row) in ("queued", "unknown"), "no report intent")
        d.update(state="accepted", receipt=receipt, error=None)
        save(row, base)
        return True


def refresh(base, row):
    """Read-only outbox lookup. Never prepare or dispatch from reconciliation."""
    import agent
    if state(row) not in ("queued", "unknown"):
        return
    try:
        entry = agent._TELETHON["linked_report"](row, None, False)
        if entry and entry["state"] == "accepted":
            reconcile(base, entry)
    except Exception:
        # An unavailable projection never authorizes closure or a new send.
        pass


def boundary(base, ctx):
    """Only at the exact private claim which authored this final decision."""
    row = work.read(base, ctx.goal.split()[1])
    claim = (row or {}).get("claim") or {}
    report = (row or {}).get("report")
    if (claim.get("run_id") == ctx.run_id and claim.get("close_only") and report
            and report["decision_revision"] == claim["close_only"]["revision"]):
        return report
    return None


def correction(report, response):
    """Reject a premature close without invoking a hand or editing the sent prefix."""
    if not report or report["delivery"]["state"] not in {"owed", "ready"}:
        return None
    calls = [b for b in response.blocks if b["type"] in ("tool_use", "tool_use_fragment")]
    subject = ("Сообщение о препятствии ещё не доставлено. Итог останется за тобой. "
               if report.get("interim") else "Итог ещё не доставлен. ")
    note = (subject + "Вызови только прямой coding_session с action=work, "
            "исходным task_id и work.action=report, revision=" + str(report["decision_revision"])
            + ". Если текста ещё нет, укажи report_text. Для явной отмены укажи cancel_reason.")
    if response.stop_reason == "end_turn" and not calls:
        return note
    if (response.stop_reason == "tool_use" and len(calls) == 1 and calls[0]["type"] == "tool_use"
            and calls[0]["name"] == "end_turn" and calls[0].get("id")):
        return [dict(type="tool_result", tool_use_id=calls[0]["id"], is_error=True, content=note)]
    return None


def recover_correction(report, model_input, model_output, journal):
    """The exact refused output may be joined once, never executed as a closing hand."""
    from types import SimpleNamespace
    feedback = correction(report, SimpleNamespace(**model_output))
    if not feedback:
        return None
    latest = next(e for e in reversed(journal) if e["kind"] == "model_output")
    prior = [e for e in journal if e["kind"] == "linked_report_refusal"]
    _check(not model_input.get("signed_thinking_omitted") and not model_output.get("signed_thinking_omitted")
           # Normal completion is journalled immediately after model_output, before
           # a possible refusal. A crash on either side of it has the same frontier.
           and all(e["kind"] == "model_completed" and e["seq"] == latest["seq"] + 1
                   and e.get("call_id") == latest["call_id"] and e.get("role") == "voice"
                   and e.get("stop_reason") == model_output["stop_reason"]
                   for e in journal if e["seq"] > latest["seq"]
                   and e["kind"].startswith(("tool_", "hand_", "model_")))
           and (not prior or (len(prior) == 1 and prior[0].get("refused_model") == latest["call_id"]
                              and prior[0].get("decision_revision") == report["decision_revision"])),
           "report correction unavailable")
    return {"report_feedback": feedback, "decision_revision": report["decision_revision"]}


def record_correction(manager, rid, revision):
    journal = list(manager.iter_events(rid, strict=True))
    latest = next(e for e in reversed(journal) if e["kind"] == "model_output")
    prior = [e for e in journal if e["kind"] == "linked_report_refusal"]
    if prior:
        _check(len(prior) == 1 and prior[0].get("refused_model") == latest["call_id"]
               and prior[0].get("decision_revision") == revision, "report still missing after closing refusal")
    else:
        manager.append_event(rid, "linked_report_refusal", refused_model=latest["call_id"],
                             decision_revision=revision)


def request(name, args, cid):
    if (name == "coding_session" and args.get("action") == "work" and
            isinstance(args.get("work"), dict) and args["work"].get("action") == "report"):
        return dict(id=cid, args=args)
    return None


def private(ctx):
    """A later independent private window may explicitly settle a stranded promise."""
    import work_closing
    return (getattr(ctx, "kind", None) == "task_window" and getattr(ctx, "scope", None) == "owner"
            and getattr(ctx, "principal_id", None) == "praxis:self"
            and not ctx.origin_chat_id and not ctx.delivery_chat_id and not ctx.origin_message_ids
            and not work_closing.linked(ctx))


def _pause_context(ctx):
    # A self alarm may lift a pause, without becoming a reporter or a delivery route.
    return private(ctx) or (getattr(ctx, "kind", None) == "wake" and ctx.scope == "owner"
                            and ctx.principal_id == "praxis:self" and not ctx.origin_chat_id
                            and not ctx.delivery_chat_id and not ctx.origin_message_ids)


def private_watch(journal):
    """A lost start never proves that a private window is unrestricted."""
    import run_manager
    watch = False
    starts = set()
    for event in journal:
        kind, cid = event["kind"], event.get("call_id")
        marked = (event.get("idempotency_key") or "").startswith("linked-decision-call:")
        if kind == "tool_started":
            starts.add(cid)
            if marked or final_action(event.get("tool"), event.get("args") or {}):
                watch = True
        else:
            _check(not marked, "private decision lost its start")
            if kind in run_manager.TOOL_OUTCOME_KINDS and cid:
                _check(cid in starts, "private result has no start")
    return watch


def _uncommitted(manager, rid, journal, start, operation, plan):
    """A valid key names a call, not its root. Require the actual request and refusal."""
    import work_bridge
    import work_closing as closing
    cid = start["call_id"]
    output = next(e for e in reversed(journal) if e["kind"] == "model_output" and e["seq"] < start["seq"])
    _, answer = closing._pair(manager, rid, output, journal)
    args = start["args"]
    _check(start.get("side_effect") is True and start.get("idempotent") is True
           and closing._events(journal, "tool_started", cid) == [start]
           and work_bridge.direct_block(answer, cid, "coding_session", args),
           "unbound private decision request")
    results = closing._events(journal, "tool_result", cid)
    if results:
        # A mixed or stale request can have a genuine refusal. A committed
        # receipt without its card must never release the rest of the window.
        result, = results
        _check(result["seq"] > start["seq"] and
               closing._result(manager, rid, result, "coding_session", cid).startswith(b"[work] "),
               "missing private decision receipt")
        return
    _check(manager.status(rid)["outstanding_call_ids"] == [cid] and
           (operation == ("coding_session", args, cid) or
            (plan is not None and plan.kind == "replay_model_tool_response"
             and len(plan.tool_calls) == 1 and plan.tool_calls[0].call_id == cid
             and plan.tool_calls[0].name == "coding_session" and plan.tool_calls[0].input == args)),
           "unfinished private decision")


def private_boundary(base, ctx, manager, *, operation=None, preparing=False, plan=None):
    """Only this run's own committed choice restricts its hands. No search for other cases."""
    import work_closing as closing
    import work_return
    rid = ctx.run_id
    journal = work_return._complete_journal(manager, rid, manager.manifest(rid))
    if not private_watch(journal):
        return _recorded_read(base, ctx, manager, journal, plan)
    status = manager.status(rid)
    _check(not status["unknown_result_call_ids"] and not status["conflicting_start_call_ids"],
           "private decision journal is inconsistent")
    for start in reversed(journal):
        if start["kind"] != "tool_started":
            continue
        cid = start["call_id"]
        args = start.get("args") or {}
        saved = start.get("idempotency_key") or ""
        marked = saved.startswith("linked-decision-call:")
        if not final_action(start["tool"], args):
            _check(not marked, "private decision start changed")
            continue
        root = args.get("task_id")
        row = (work.read(base, root) if isinstance(root, str) and work.ROOT.fullmatch(root) else None)
        # Identify the commitment by the run and call on the card. A damaged
        # key must not turn an already committed decision into a free window.
        call = (row or {}).get("calls", {}).get(work.digest([rid, cid]))
        if not call or not call["receipt"].get("report_basis"):
            if marked:
                _check(row and saved == decision_key(rid, cid), "unbound private start")
                _uncommitted(manager, rid, journal, start, operation, plan)
            continue
        _check(saved == decision_key(rid, cid) and start.get("side_effect") is True
               and start.get("idempotent") is True, "private decision key changed")
        receipt = call["receipt"]
        entry = row["history"][receipt["revision"] - 1]
        rep = row["report"]
        _check(work._authored(row, entry, "coding_session") and entry["origin"] == call["origin"]
               and rep["decision_revision"] == entry["revision"]
               and work_return._allow(base, row, manager, require_open=True),
               "private decision has changed")
        if operation and operation == ("coding_session", args, cid):
            # Only the original outstanding operation may recover its local receipt.
            from types import SimpleNamespace
            prove_started_decision(manager, row, entry, journal,
                                   SimpleNamespace(call_id=cid, name="coding_session", input=args))
            return rep
        if plan is not None and not pending(row) and status["outstanding_call_ids"]:
            outstanding = [c for c in plan.tool_calls if c.state == "outstanding"]
            if any(request(c.name, c.input, c.call_id) for c in outstanding):
                return _private_receipt(base, ctx, manager, row, entry, journal, plan)
        if plan is not None and pending(row):
            _check(not plan.outbound and plan.kind not in ("authored_output", "checkpoint_control"),
                   "pending report cannot land another effect")
            if plan.kind == "continue_checkpoint" and plan.model_output and not plan.tool_calls:
                return _private_correction(base, ctx, manager, row, entry, journal, plan)
        if preparing:
            _, result = closing._decision_result(manager, row, entry, journal)
            _check(sum(e["kind"] == "model_input" and e["seq"] > result["seq"] for e in journal) <= 3,
                   "private report needs reconciliation")
            return rep
        if operation:
            report = request(*operation)
            if report and report["args"].get("task_id") == root:
                # admit() reopens both journals and checks the singleton before any card edit.
                return rep
            _check(operation[0] == "end_turn", "only the direct report or a verified close is available")
            output = next(e for e in reversed(journal) if e["kind"] == "model_output")
            inputs, answer = closing._pair(manager, rid, output, journal)
            native = closing.native_request(answer["blocks"], inputs["tools"])
            _check(native and native["id"] == operation[2] and native["args"] == operation[1],
                   "only a direct closing request may end the decision window")
        if not pending(row) or operation:
            _report_journal(manager, journal)
            closing._decision_result(manager, row, entry, journal)
            confirm_closed(manager, row, journal, entry)
        return rep
    return _recorded_read(base, ctx, manager, journal, plan)


def _receipt_request(ctx, manager, journal, plan):
    """Validate a single outstanding direct call against the original model pair."""
    import work_bridge
    import work_closing as closing
    rid = ctx.run_id
    _check(manager.manifest(rid)["status"] in ("paused", "running")
           and not (manager.manifest(rid).get("control") or {}).get("action")
           and plan.run_id == rid and plan.kind == "replay_model_tool_response"
           and not plan.outbound and len(plan.tool_calls) == 1, "unbound private report recovery")
    call, = plan.tool_calls
    cid = call.call_id
    req = request(call.name, call.input, cid)
    start, = closing._events(journal, "tool_started", cid)
    output = next(e for e in reversed(journal) if e["kind"] == "model_output")
    inputs, answer = closing._pair(manager, rid, output, journal)
    block = work_bridge.direct_block(answer, cid, "coding_session", start["args"])
    _check(req and block and call.state == "outstanding" and call.replayable
           and call.replay_basis == "idempotency_key"
           and start.get("side_effect") is True and start.get("idempotent") is True
           and inputs == plan.model_input and answer == plan.model_output,
           "completed report belongs to another invocation")
    return req, block, start, output


def _read_binding(root, version, report, request_sha256, receipt):
    """Bind the exact outbox proof even when this card revision predates the ACK."""
    d = report["delivery"]
    fields = [root, version, report, request_sha256]
    _check(receipt and d["state"] in ("queued", "unknown", "accepted"), "missing report acceptance")
    if d["state"] == "accepted":
        # Already included in the snapshot. Preserve the original event format.
        _check(d["receipt"] == receipt, "report receipt changed")
    else:
        fields.append(receipt)
    return work.digest(fields)


def _confirmed_receipt(row):
    """I/O at resume admission is a hold, not a change of principal."""
    import agent
    import work_return
    try:
        saved = agent._TELETHON["linked_report"](row, None, False)
    except (OSError, telegram_outbox.TelegramOutboxIntegrityError) as exc:
        if not isinstance(exc, OSError) and not isinstance(exc.__cause__, OSError):
            raise  # A malformed journal is not a transient sync error.
        raise work_return.TemporarilyStopped("cannot confirm linked report receipt") from exc
    return check_entry(row, saved)


def _recorded_read(base, ctx, manager, journal, plan):
    """A third window read a receipt but never owned the decision or the send.

    Only its own confirmed read can restore a local result after the card moves on.
    Reconstruct from the recorded history prefix. Never write it back or dispatch.
    """
    # Live nested hands carry context and run_id only, not a resume plan.
    if getattr(plan, "kind", None) != "replay_model_tool_response":
        return None
    import work_return
    done = {e["call_id"] for e in journal if e["kind"] == "tool_result"}
    pending_reads = [e for e in journal if e["kind"] == "linked_report_read" and e["reader"] not in done]
    if not pending_reads:
        return None
    marker, = pending_reads
    req, block, start, _ = _receipt_request(ctx, manager, journal, plan)
    rid, cid, args = ctx.run_id, req["id"], req["args"]
    root, version = args["task_id"], marker["card_revision"]
    # A successful resume claim changes only the planned paused status.
    from dataclasses import replace
    current = manager.context(rid)
    _check(private(current) and current == replace(ctx, status=current.status) and marker["reader"] == cid
           and marker["receipt_key"] == replay_key(rid, cid) and marker["seq"] > start["seq"]
           and type(version) is int and version > 0, "unbound report read")
    row = work.read(base, root)
    _check(row and row["revision"] >= version and work_return._allow(base, row, manager, require_open=True),
           "report history unavailable")
    history = row["history"][:version]
    rep = next(e["report_snapshot"] for e in reversed(history) if "report_snapshot" in e)
    prior = dict(row, history=history, revision=version, report=rep)
    validate(prior)
    rev = rep["decision_revision"]
    origin = work.digest(dict(tool="coding_session", args=block["input"]))
    _check(work.last_decision(prior)["revision"] == rev, "recorded decision changed")
    entry = history[rev - 1]
    author = entry["origin"]["run_id"]
    manifest = manager.manifest(author)
    _check(manifest["status"] in ("done", "failed") and not (manifest.get("control") or {}).get("action"),
           "report decision unavailable")
    previous = work_return._terminal_evidence(manager, {"run_id": author}, manifest)
    choice = guard(manager, prior, None, entry, journal, req, started=True, prior=previous)
    source(base, prior, manager)
    body, d = rep["draft"]["text"], rep["delivery"]
    _check(rid not in (author, d["run_id"]) and "cancel_reason" not in choice
           and choice.get("report_text", body) == body, "recorded report read changed")
    receipt = _confirmed_receipt(prior)
    _check(marker["binding"] == _read_binding(root, version, rep, origin, receipt),
           "recorded read differs from the accepted receipt")
    result = dict(state="accepted", revision=rev, receipt=receipt)
    return dict(committed_report=result, report_call=cid, report_input=args)


def _private_receipt(base, ctx, manager, row, entry, journal, plan):
    """Reconstruct one lost local ResultRef. Never enter dispatch, even on late acceptance."""
    import work_closing as closing
    rid, revision = ctx.run_id, entry["revision"]
    _check(not row.get("claim") and work.last_decision(row)["revision"] == revision,
           "unbound private report recovery")
    req, block, _, output = _receipt_request(ctx, manager, journal, plan)
    cid = req["id"]
    issued = report_intent(row, revision)["origin"]
    _check(issued["run_id"] == rid, "completed report belongs to another invocation")
    choice = guard(manager, row, None, entry, journal, req, started=True)
    _later_owner(base, row, manager, entry, ctx, "cancel_reason" in choice)
    if issued["call_id"] == cid:
        _check(issued["request_sha256"] == work.digest(dict(tool="coding_session", args=block["input"])),
               "completed report belongs to another invocation")
    else:
        # A new call can only read an earlier acceptance. Prove the original
        # ResultRef predates this request and retain the original dispatch owner.
        previous, = closing._events(journal, "tool_result", issued["call_id"])
        current, = closing._events(journal, "model_input", output["call_id"])
        _check(state(row) == "accepted" and previous["seq"] < current["seq"],
               "no earlier accepted report to read")
        confirm_closed(manager, row, journal, entry)
    result = dict(state=state(row), revision=revision)
    rep = row["report"]
    if state(row) == "accepted":
        d = rep["delivery"]
        _check("cancel_reason" not in choice and d["run_id"] == rid and d["call_id"] == issued["call_id"]
               and choice.get("report_text", rep["draft"]["text"]) == rep["draft"]["text"]
               and d["receipt"] == _confirmed_receipt(row),
               "accepted outbox receipt differs")
        result["receipt"] = d["receipt"]
    else:
        _check(state(row) == "refused" and "report_text" not in choice and choice.get("cancel_reason")
               and choice["cancel_reason"] == rep["cancel_reason"], "withdrawal differs")
    return dict(committed_report=result, report_call=cid, report_input=req["args"])


def _private_correction(base, ctx, manager, row, entry, journal, plan):
    """Resume a refused private close from this decision's own saved frontier."""
    import work_closing as closing
    import work_return
    rid = ctx.run_id
    _check(not row.get("claim") and work.last_decision(row)["revision"] == entry["revision"]
           and manager.manifest(rid)["status"] in ("paused", "running")
           and not (manager.manifest(rid).get("control") or {}).get("action"),
           "decision no longer owns this correction")
    _report_journal(manager, journal)
    _, result = closing._decision_result(manager, row, entry, journal)
    latest = next(e for e in reversed(journal) if e["kind"] == "model_output")
    inputs, answer = closing._pair(manager, rid, latest, journal)
    first, = closing._events(journal, "model_input", latest["call_id"])
    cp = next(e for e in reversed(journal) if e["kind"] == "run_checkpoint")
    saved = work_return._artifact(manager.path(rid), cp)
    _check(result["seq"] < cp["seq"] < first["seq"] < latest["seq"]
           and inputs == plan.model_input and answer == plan.model_output
           and all(saved.get(k) == plan.checkpoint.get(k) for k in
                   ("schema", "iteration", "messages", "system", "tools", "work_loop")),
           "changed private correction checkpoint")
    _later_owner(base, row, manager, entry, ctx, False)
    correction = recover_correction(row["report"], inputs, answer, journal)
    _check(correction, "private decision has no correctable close")
    return correction


def _private_evidence(manager, rid, current, *, pause=False):
    import work_return
    manifest = manager.manifest(rid)
    ctx = manager.context(rid)
    _check((_pause_context(ctx) if pause else private(ctx)) and not (manifest.get("control") or {}).get("action")
           and manifest["status"] in (("running", "paused") if rid == current else ("done", "failed")),
           "private decision evidence not released")
    journal = (work_return._complete_journal(manager, rid, manifest) if rid == current else
               work_return._terminal_evidence(manager, {"run_id": rid}, manifest))
    _report_journal(manager, journal)
    return journal


def _settled_block(manager, row, history, block, journal):
    """Verify the old obligation as it stood before the next explicit choice."""
    import work_closing as closing
    _check(work._authored(row, block, "coding_session"), "unverified previous block")
    closing._decision_result(manager, row, block, journal)
    if not block.get("report_required"):
        return
    rev = block["revision"]
    end = next((e["revision"] - 1 for e in history[rev:] if e["action"] in work.CHOICES), len(history))
    snapshot = next(e["report_snapshot"] for e in reversed(history[rev-1:end]) if e.get("report_snapshot"))
    prior = dict(row, history=history[:end], revision=end, report=snapshot)
    validate(prior)
    event = report_intent(prior, rev)
    author = event["origin"]["run_id"]
    if author != block["origin"]["run_id"]:
        journal = _private_evidence(manager, author, None)
    confirm_closed(manager, prior, journal, block, archived=True)


def _claim_release(row, manager, history, released):
    """A failed or ambiguous return must never fall back to the original acceptance."""
    import work_closing as closing
    import work_return
    claim = released["claim"]
    rid = claim["run_id"]
    _, manifest = work_return._matching(manager, row["root_id"], claim, row)
    _check(manifest and manifest["status"] == released["status"] and not (manifest.get("control") or {}).get("action")
           and not claim.get("run_unverified") and claim.get("created") and claim.get("proof")
           and claim["presented"] == claim["keys"] and claim["keys"]
           and work_return._presenting_claim(row, rid) == claim, "prior return not released")
    previous = work_return._terminal_evidence(manager, claim, manifest)
    _report_journal(manager, previous)
    seal = claim.get("close_only")
    import work_exit
    _check((released['action'] == 'run_done' and released['status'] == 'done') or
           (released['status'] == 'failed' and ((seal or {}).get('action') == 'block' or
            (not seal and released['action'] == 'run_ended_after_response' and work_exit.exhausted(previous)))),
           'no completed return to decide')
    prior = None
    if seal:
        prior = history[seal["revision"] - 1]
        action = prior["action"]
        _check(action in ("defer", "block") and prior["origin"]["run_id"] == rid
               and work._authored(row, prior, "coding_session")
               and seal == closing.seal(claim, row["start_seal"], prior["origin"], action, prior["revision"]),
               "decision already taken")
        if action == "block":
            _settled_block(manager, row, history, prior, previous)
        else:
            closing._decision_result(manager, row, prior, previous)
    else:
        _check(not claim.get("stop_requested"), "prior return stopped")
    keys = work.claim_keys(claim)
    _check(all(row["results"][k].get("settled") == rid for k in keys),
           "prior presentation not settled")
    return set(keys), prior


def _accept_release(base, row, manager, history):
    """Before any linked return, only the original, completed promise is authority."""
    import work_return
    source(base, row, manager)
    rid = row["source_run"]
    manifest = manager.manifest(rid)
    journal = work_return._terminal_evidence(manager, {"run_id": rid}, manifest)
    _check_tool_outcomes(manager, journal)
    _check(row["durable_source"] and history[0]["action"] == "accept" and history[0]["revision"] == 1
           and history[0]["origin"] == work._verified(work.task(base, row["root_id"]))["origin"]
           and not (manifest.get("control") or {}).get("action")
           and not any(e["action"] in ("input", "supplement_input") or
                       ((e.get("problem") or {}).get("reconciled_run") or {}).get("proof") for e in history),
           "original promise not released")
    return journal


def _condition_key(row, history, pause):
    """Only the winner of this exact authored wait can substitute for resume."""
    target = pause.get("resume_on")
    rev = pause["revision"]
    _check(pause["action"] == "defer" and target and not pause.get("resume_barrier") and any(
        e["action"] == "wait" and e.get("target") == target and work._authored(row, e, "remind_self")
        for e in history[:rev-1]), "need the explicit resume after pause")
    winners = []
    for event in history[rev:]:
        if event["action"] == "result" and event.get("resumed") and event.get("expected"):
            item = row["results"][event["result"]]
            if (item.get("via_condition") and item.get("expected") and not item.get("superseded")
                    and item["fact"]["target"] == target and work.Outcome.read(item["fact"]).can_release_pause):
                winners.append(event["result"])
    _check(len(winners) == 1, "unverified conditional release")
    return winners[0]


def _report_evidence(manager, row, key):
    """A missing subscription silences dispatch, not a proven direct read."""
    import work_return
    item = row["results"][key]
    if any(item.get(k) for k in ("quiet", "superseded", "paused")):
        return False
    if item["muted"]:
        shown = item.get("shown") or {}
        if (item.get("expected") is not False or item.get("barrier_id") or not shown
                or item.get("settled") != shown["run_id"]
                or not any(e["action"] == "poll_input" and e["result"] == key and e["proof"] == shown
                           for e in row["history"])
                or not any(p["origin"]["run_id"] == shown["run_id"]
                           and work_return._poll_artifact(manager, p["origin"]) is not None
                           and work_return._poll_proof(manager, p, shown, fact=item["fact"]) == shown
                           for p in item.get("polls", ()))):
            return False
    return work_return.presentation_valid(manager, row, key)


def _reconciled_release(base, row, manager, entry, active_id):
    """Use the original presentation, never the cancelled turn as a decision.

    Revalidate the two independent receipts (failed diagnostic and work
    reconciliation) on every use, including immediately before delivery.
    """
    import work_bridge
    import work_closing as closing
    import work_receipts
    import work_return
    claim = entry['problem']['reconciled_run']
    rid = claim['run_id']
    _check(work._authored(row, entry, 'coding_session') and
           row['calls'][entry['origin']['call_key']]['receipt'].get('problem') == entry['problem'] and
           claim.get('created') and claim.get('proof') and claim.get('presented') == claim['keys'] and
           not claim.get('stop_requested') and not claim.get('close_only') and
           work_return._presenting_claim(row, rid) == claim, 'unverified reconciled return')
    evidence = _private_evidence(manager, entry['origin']['run_id'], active_id, pause=True)
    closing._decision_result(manager, row, entry, evidence)
    _, manifest = work_return._matching(manager, row['root_id'], claim, row)
    _check(manifest and manifest['status'] == 'cancelled' and not manifest.get('control'),
           'reconciled return still active')
    # A reset is published before its arbiter updates the WAL. If close
    # wins the race the outstanding marker can be the only trace of it.
    try:
        (manager.base / 'memory/.control/run-cancel' / (rid + '.json')).lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise work.Conflict('cannot verify interrupted return controls') from exc
    else:
        raise work.Conflict('independent control on interrupted return')
    journal = work_return._terminal_evidence(manager, claim, manifest)
    errors = [e for e in journal if e['kind'] == 'tool_uncertain_error']
    fixes = [e for e in journal if e['kind'] == 'tool_reconciled']
    changes = [e for e in journal if e['kind'] == 'status_changed']
    _check(len(errors) == len(fixes) == 1 and len(changes) >= 3, 'ambiguous failed read')
    error, fix = errors[0], fixes[0]
    failed, paused, closed = changes[-3:]
    cid = error['call_id']
    starts = closing._events(journal, 'tool_started', cid)
    _check(len(starts) == 1 and [e for e in journal if e['kind'] in work.run_manager.TOOL_OUTCOME_KINDS
                                 and e.get('call_id') == cid] == [fix], 'ambiguous tool resolution')
    start = starts[0]
    args = start['args']
    output = next((e for e in reversed(journal) if e['kind'] == 'model_output' and e['seq'] < start['seq']), None)
    _check(output, 'missing diagnostic request')
    # A user can pause an already paused run. Closing it clears manifest.control
    # without a status transition for that pause. Never borrow this presentation
    # after another intervention, even if the final close was ours.
    controls = [e for e in journal if e['seq'] > output['seq'] and
                (e['kind'] == 'control_requested' or e.get('control_action'))]
    _check(controls == [paused, closed], 'independent control on interrupted return')
    _, answer = closing._pair(manager, rid, output, journal)
    _check(start['tool'] == fix['tool'] == 'coding_agent' and args.get('action') == 'poll' and
           args.get('task_id') == row['root_id'] and work_bridge.direct_block(answer, cid, 'coding_agent', args)
           and work_receipts.lookup(base, row['root_id'], args.get('agent_id'))['reason'] == 'nested_unit'
           and start['seq'] < error['seq'] < failed['seq'] < fix['seq'] < paused['seq'] < closed['seq']
           and fix.get('side_effect') == start.get('side_effect') and fix.get('evidence')
           and fix.get('idempotency_key') == start.get('idempotency_key', '') and fix['outcome'] == 'failed'
           and failed['to_status'] == paused['from_status'] == 'in_doubt'
           and failed.get('details') == dict(call_id=cid, tool='coding_agent')
           and paused['to_status'] == closed['from_status'] == 'paused'
           and paused.get('control_action') == 'resolve_in_doubt' and closed.get('control_action') == 'cancel'
           and paused.get('details') == dict(resolved_call_id=cid, outcome='failed')
           and fix.get('resolved_by') == paused.get('requested_by') == closed.get('requested_by') == 'praxis:self',
           'expected a failed nested diagnostic and explicit close')
    # Historical records have no structured cause or inner call_id. Accept
    # only the exact old local conflict, never an arbitrary transport failure.
    import run_resume
    try:
        _check(error.get('name') == 'coding_agent-uncertain-error' and
               run_resume.read_full_result_bytes(manager, rid, error['result']) ==
               b'[tool_error Conflict] unconfirmed worker result during linked poll',
               'unexpected diagnostic error')
    except (work.run_manager.RunError, run_resume.ResumeEvidenceError, OSError) as exc:
        raise work.Conflict('cannot verify failed diagnostic') from exc
    # Exclude only the diagnostic failure proved above, never edit its WAL.
    _report_journal(manager, [e for e in journal if e is not error])
    keys = work.claim_keys(claim)
    _check(keys and all(row['results'][k].get('settled') == rid for k in keys),
           'reconciled presentation not settled')
    return set(keys), None


def _prior_releases(base, row, manager, results, active_id, *, checked=None):
    """A new presentation cannot release an older, interrupted one for it."""
    owners = {(row['results'][k].get('shown') or {}).get('run_id') for k in results}
    if not owners:
        return
    for event in row['history']:
        if event is checked or event['action'] != 'reconcile':
            continue
        claim = (event.get('problem') or {}).get('reconciled_run') or {}
        if claim.get('proof') and claim['run_id'] in owners and claim.get('run_unverified'):
            _reconciled_release(base, row, manager, event, active_id)


def _released(base, row, manager, cutoff, results, active_id):
    """Rebuild the same basis at decision and send, even after the phase has changed."""
    import work_closing as closing
    import work_return
    history = row["history"][:cutoff]
    released = next((e for e in reversed(history)
                     if e["action"] in ("run_done", "run_ended_after_response") or
                     (e['action'] == 'reconcile' and
                      ((e.get('problem') or {}).get('reconciled_run') or {}).get('proof'))), None)
    polls = set()
    if released:
        if released['action'] == 'reconcile':
            keys, pause = _reconciled_release(base, row, manager, released, active_id)
        else:
            keys, pause = _claim_release(row, manager, history, released)
        source_journal = None
    else:
        source_journal = _accept_release(base, row, manager, history)
        released = history[0]
        keys, pause = set(), None
        # A finish has already passed work.decide's per-criterion gate. Personal
        # research may have no worker keys. _later_owner rechecks the exact
        # personal sources and journal before dispatch via check_criteria.
        # Do not let unresolved reads impersonate an empty history. A new
        # result after this choice is governed separately by report_tail.
        for event in history:
            if event["action"] in ("poll", "poll_shown", "poll_input"):
                polls.add(event["result"])
            elif event["action"] == "result":
                key = event["result"]
                # The initial result may itself have come from a poll. A later
                # read has its own event and must not alter a frozen basis.
                later = [e.get("inline") for e in row["history"][event["revision"]:]
                         if e["action"] == "poll" and e["result"] == key]
                if any(p not in later for p in row["results"][key].get("polls", ())):
                    polls.add(key)
        polls.update(results)
    # Each completed block is its own decision. A later answer requires a
    # fresh author action and never borrows the old draft or the old receipt.
    for event in history[released["revision"]:]:
        if event["action"] not in ("block", "resume", "defer", "finish", "drop"):
            continue
        _check(event["action"] not in ("finish", "drop") and work._authored(row, event, "coding_session"),
               "previous decision not renewable")
        author = event["origin"]["run_id"]
        if source_journal and author == row["source_run"] and event["action"] in ("defer", "resume"):
            proof = source_journal
        else:
            proof = _private_evidence(manager, author, active_id,
                                      pause=event["action"] != "block" or not event.get("report_required"))
        if event["action"] == "block":
            _settled_block(manager, row, history, event, proof)
        else:
            closing._decision_result(manager, row, event, proof)
        pause = event if event["action"] != "resume" else None
    if pause:
        polls.add(_condition_key(row, history, pause))
    if polls:
        # Reserve the exact first response. A preview, missing ResultRef or still
        # uncertain read is not an alternative to a completed return.
        inputs = {e["result"]: e["proof"] for e in history if e["action"] == "poll_input"}
        for k in polls:
            item = row["results"][k]
            shown = item.get("shown")
            _check(shown and shown == inputs.get(k) and item.get("settled") == shown["run_id"]
                   and any(p["origin"]["run_id"] == shown["run_id"]
                           and work_return._poll_artifact(manager, p["origin"]) is not None
                           and work_return._poll_proof(manager, p, shown, fact=item["fact"]) == shown
                           for p in item.get("polls", ())), "unverified direct poll")
        for rid in {inputs[k]["run_id"] for k in polls}:
            if rid != row["source_run"]:
                _private_evidence(manager, rid, active_id, pause=True)
    keys = sorted(keys | polls | set(results))
    _prior_releases(base, row, manager, keys, active_id, checked=released)
    _check(work_return._unchanged(base, row, keys) and all(
        _report_evidence(manager, row, k) for k in keys), "presentation changed")
    basis = dict(released=work.digest(released), keys=keys)
    if polls:
        basis["polls"] = work.digest({k: inputs[k] for k in polls})
    return basis


def _later_choice(base, row, manager, ctx, origin, choice):
    """Bind an explicit private choice to its singleton model call and current evidence."""
    import work_return
    import work_closing as closing
    import work_bridge
    import tool_offerings
    rid, cid = ctx.run_id, origin["call_id"]
    manifest = manager.manifest(rid)
    _check(work_return._allow(base, row, manager, require_open=True)
           and manager.context(rid) == ctx and manifest["status"] == "running"
           and not (manifest.get("control") or {}).get("action")
           and not any(work.eligible(item) for item in row["results"].values()),
           "private decision not admitted")
    journal = work_return._complete_journal(manager, rid, manifest)
    _report_journal(manager, journal)
    start, = closing._events(journal, "tool_started", cid)
    output = next(e for e in reversed(journal) if e["kind"] == "model_output")
    inputs, answer = closing._pair(manager, rid, output, journal)
    block = work_bridge.direct_block(answer, cid, "coding_session", start["args"])
    _check(start["tool"] == "coding_session" and start["seq"] > output["seq"]
           and start.get("idempotency_key") == decision_key(rid, cid)
           and manager.status(rid)["outstanding_call_ids"] == [cid]
           and block and answer["stop_reason"] == "tool_use"
           and len([b for b in answer["blocks"] if b["type"] in ("tool_use", "tool_use_fragment")]) == 1
           and origin["request_sha256"] == work.digest(dict(tool="coding_session", args=block["input"]))
           and "coding_session" in tool_offerings.local_function_names(inputs["tools"]),
           "need one direct private decision")
    source(base, row, manager)
    basis = _released(base, row, manager, row["revision"], choice.get("results", []), rid)
    _check(manager.manifest(rid) == manifest and work_return._allow(base, row, manager, require_open=True),
           "private decision interrupted")
    return basis


def _later_owner(base, row, manager, entry, ctx, withdraw):
    import work_return
    import work_closing as closing
    revision = entry["revision"]
    origin = entry["origin"]
    prior = origin["run_id"]
    _check(private(manager.context(prior)) and work._authored(row, entry, "coding_session")
           and row["author_phase"] == work.CHOICES[entry["action"]]
           and entry["author_phase"] == row["author_phase"] and entry["phase"] == "reporting"
           and row["calls"][origin["call_key"]]["receipt"]["report_basis"] == entry["report_basis"],
           "private decision owner changed")
    basis = _released(base, row, manager, revision - 1, entry["results"], ctx.run_id)
    _check(basis == entry["report_basis"]
           and closing.report_tail(row, revision, basis["keys"], withdraw=withdraw)
           and all(row["results"][k].get("decision") == origin["call_key"] for k in entry["results"]),
           "private decision evidence changed")
    closing.check_criteria(base, row, manager, entry)
    if prior == ctx.run_id:
        return None
    original = manager.manifest(prior)
    _check(original["status"] in ("failed", "done") and not (original.get("control") or {}).get("action"),
           "decision window not released")
    return work_return._terminal_evidence(manager, {"run_id": prior}, original)


def report_authors(row):
    """The decision and the first draft may belong to different runs."""
    revision = row['report']['decision_revision']
    entry = row['history'][revision - 1]
    authors = {entry['origin']['run_id']}
    for event in row['history'][revision:]:
        if event['action'] == 'report' and (event.get('report_snapshot') or {}).get('draft'):
            authors.add(event['origin']['run_id'])
            break
    return authors


def check_resets(manager, authors, locks=None):
    import step_control
    for rid in sorted(authors):
        marker = manager.base / 'memory/.control/run-cancel' / (manager.path(rid).name + '.json')
        if locks is not None:
            locks.enter_context(step_control.request_lock(marker))
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        raise work.Conflict('linked report reset requested')


def admit(base, ctx, manager, req):
    """New dispatch after a failed return requires both journals. Never start a run here."""
    import work_closing as closing
    import work_return
    if not private(ctx):
        work_return.before_tool(base, ctx, manager, reporting=req, started=True)
        return None
    root = req["args"]["task_id"]
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        _check(row and not row.get("claim") and row.get("report")
               and work_return._allow(base, row, manager, require_open=True), "not a stranded report")
        revision = row["report"]["decision_revision"]
        _check(revision and work.last_decision(row)["revision"] == revision, "decision changed")
        if state(row) == "refused":
            origin = report_intent(row, revision)["origin"]
            _check(origin["run_id"] == ctx.run_id and origin["call_id"] == req["id"],
                   "promise explicitly withdrawn")
        entry = row["history"][revision - 1]
        withdraw = "cancel_reason" in work._choice(req["args"]["work"])
        if entry.get("report_basis"):
            claim = None
            old = _later_owner(base, row, manager, entry, ctx, withdraw)
        else:
            prior = entry["origin"]["run_id"]
            claim = work_return._presenting_claim(row, prior)
            _, original = work_return._matching(manager, root, claim, row)
            _check(original["status"] in ("failed", "done") and not (original.get("control") or {}).get("action")
                   and not manager.context(prior).origin_chat_id, "prior run not released")
            old = work_return._terminal_evidence(manager, claim, original)
            entry = closing.owner(base, row, claim, manager.context(prior), manager, archived=True, withdraw=withdraw)
            keys = set(work.claim_keys(claim)) | set(entry["results"])
            _check(work_return._unchanged(base, row, keys) and all(
                _report_evidence(manager, row, k) for k in keys), "decision facts changed")
        current = manager.manifest(ctx.run_id)
        _check(current["status"] == "running" and manager.context(ctx.run_id) == ctx
               and not (current.get("control") or {}).get("action"), "private authority changed")
        journal = work_return._complete_journal(manager, ctx.run_id, current)
        guard(manager, row, claim, entry, journal, req, started=True, prior=old)
        _check(manager.manifest(ctx.run_id) == current and work_return._allow(base, row, manager, require_open=True),
               "private report interrupted")
        return row["revision"]


def _report_journal(manager, events):
    """Check each participating private window, including a separate draft author."""
    import agent
    import work_return
    rid = events[0]["run_id"]
    channel, _ = agent._load_exact_run_channel(manager, manager.context(rid))
    _check(channel.praxis_self and not channel.owner and not channel.unattended_mail
           and channel.chat_id is None, "not an independent private window")
    work_return._calls(manager, rid)
    _check_tool_outcomes(manager, events)
    _check(not any(e["kind"] == "hand_requested" for e in events), "unconfirmed result in report evidence")
    answered = {e["call_id"] for e in events if e["kind"] == "model_output"}
    unanswered = [e for e in events if e["kind"].startswith("model_")
                  and e.get("call_id") not in answered]
    _check(work_return._no_dispatch(unanswered), "unconfirmed report model invocation")


def _check_tool_outcomes(manager, events):
    status = manager.status(events[0]["run_id"])
    _check(not status["unknown_result_call_ids"] and not status["conflicting_start_call_ids"]
           and not any(e["kind"] == "tool_uncertain_error" or
                       (e["kind"] == "tool_result" and (e.get("metadata") or {}).get("outcome") == "in_doubt")
                       for e in events), "unconfirmed result in report evidence")


def _prove_attempt(manager, row, entry, journal, prior, active_id, attempt, *, wrote_text):
    """Bind each held request and the first authored text to the exact decision."""
    import tool_offerings
    import work_bridge
    import work_closing as closing
    import work_return
    origin = attempt["origin"]
    held = attempt["report_state"] == "ready"
    rid, cid = origin["run_id"], origin["call_id"]
    if rid == journal[0]["run_id"]:
        events = journal
    elif prior and rid == prior[0]["run_id"]:
        events = prior
    else:
        manifest = manager.manifest(rid)
        _check(private(manager.context(rid)) and manifest["status"] in ("done", "failed")
               and not (manifest.get("control") or {}).get("action"), "unreleased author window")
        events = work_return._terminal_evidence(manager, {"run_id": rid}, manifest)
        _report_journal(manager, events)
    start, = closing._events(events, "tool_started", cid)
    output = next(e for e in reversed(events) if e["kind"] == "model_output" and e["seq"] < start["seq"])
    inputs, answer = closing._pair(manager, rid, output, events)
    args = start["args"]
    block = work_bridge.direct_block(answer, cid, "coding_session", args)
    body = row["report"]["draft"]
    expected = dict(action="report", revision=entry["revision"])
    choice = work._choice(args["work"])
    if wrote_text or "report_text" in choice:
        expected["report_text"] = body["text"]
    _check(attempt["report_snapshot"]["draft"] == body and attempt["action"] == "report"
           and start["tool"] == "coding_session" and start.get("idempotency_key") == replay_key(rid, cid)
           and block and answer["stop_reason"] == "tool_use"
           and len([b for b in answer["blocks"] if b["type"] in ("tool_use", "tool_use_fragment")]) == 1
           and "coding_session" in tool_offerings.local_function_names(inputs["tools"])
           and origin["request_sha256"] == work.digest(dict(tool="coding_session", args=block["input"]))
           and args["action"] == "work" and args["task_id"] == row["root_id"]
           and work.digest(choice) == work.digest(expected), "report text changed")
    results = closing._events(events, "tool_result", cid)
    if results or events is not journal or cid != active_id:
        result, = results
        _check(result["seq"] > start["seq"], "invalid author receipt")
        payload = closing._result(manager, rid, result, "coding_session", cid)
        if held:
            required = dict(state="ready", error="held_before_intent", revision=entry["revision"])
            _check(attempt["report_snapshot"]["delivery"]["error"] == required["error"]
                   and work.digest(json.loads(payload)) == work.digest(required),
                   "previous hold contradicts its recorded outcome")


def guard(manager, row, claim, entry, journal, req, *, started, resume=False, prior=None):
    """Only a later, direct singleton request may enter the report executor."""
    import work_closing as closing
    import work_return
    import tool_offerings
    _report_journal(manager, journal)
    if prior:
        _report_journal(manager, prior)
    rid = journal[0]["run_id"]
    cid = req["id"]
    args = req["args"]
    choice = work._choice(args["work"])
    rep = row.get("report")
    _check(rep and entry and entry["action"] in FINAL
           and entry["revision"] == rep["decision_revision"] == choice.get("revision")
           and type(choice["revision"]) is int and choice.get("action") == "report"
           and set(choice) <= {"action", "revision", "report_text", "cancel_reason"}
           and set(args) == {"action", "task_id", "work"} and args["task_id"] == row["root_id"],
           "report must name the current decision")
    _, decision_result = closing._decision_result(manager, row, entry, prior or journal)
    if not entry.get('report_basis'):
        _prior_releases(manager.base, row, manager, entry['results'], rid)
    out = next(e for e in reversed(journal) if e["kind"] == "model_output")
    inputs, answer = closing._pair(manager, rid, out, journal)
    original, = closing._events(journal, "model_input", out["call_id"])
    calls = [b for b in answer["blocks"] if b["type"] in ("tool_use", "tool_use_fragment")]
    _check((prior or decision_result["seq"] < original["seq"]) and len(calls) == 1
           and answer["stop_reason"] == "tool_use" and calls[0]["type"] == "tool_use"
           and calls[0]["name"] == "coding_session" and calls[0]["id"] == cid
           and work.matches_dispatch("coding_session", calls[0]["input"], args)
           and "coding_session" in tool_offerings.local_function_names(inputs["tools"])
           and (prior or (claim is None and entry.get("report_basis"))
                or work_return._exact_bundle(inputs["messages"], claim)),
           "report needs a direct singleton")
    if not prior and claim is not None:
        _check(work_return._proof(manager, manager.path(rid), claim, preparing=out["call_id"]),
               "report presentation changed")
    original_body = (entry.get("report_snapshot") or {}).get("draft")
    requested_body = (closing._events(prior or journal, "tool_started", entry["origin"]["call_id"])[0]
                      ["args"]["work"].get("report_text"))
    _check((original_body or {}).get("text") == requested_body
           and (not original_body or original_body == rep.get("draft")), "decision draft changed")
    # Every previous attempt that permits a new dispatch must prove it stopped
    # before intent. Also validate authorship when the decision had no text.
    attempts = row["history"][entry["revision"]:]
    author = None
    if not original_body and rep.get("draft"):
        author = next(e for e in attempts if (e.get("report_snapshot") or {}).get("draft"))
    for held in (e for e in attempts if e["action"] == "report" and e["report_state"] == "ready"):
        first = bool(author and held["origin"] == author["origin"])
        _prove_attempt(manager, row, entry, journal, prior, cid, held, wrote_text=first)
        if first:
            author = None
    if author:
        _prove_attempt(manager, row, entry, journal, prior, cid, author, wrote_text=True)
    status = manager.status(rid)
    starts = closing._events(journal, "tool_started", cid)
    results = closing._events(journal, "tool_result", cid)
    _check(status["outstanding_call_ids"] == ([cid] if started else [])
           and (not results or (resume and len(results) == 1))
           and len(starts) == int(started or bool(results)), "conflicting report journal")
    if starts:
        s = starts[0]
        _check(s["tool"] == "coding_session" and s["seq"] > out["seq"] and s["args"] == args
               and s.get("idempotency_key") == replay_key(rid, cid), "unbound report start")
    return choice


def decision_key(rid, cid):
    return "linked-decision-call:" + work.digest([rid, cid])


def final_action(name, args):
    return (name == "coding_session" and args.get("action") == "work"
            and isinstance(args.get("work"), dict) and args["work"].get("action") in FINAL)


def prove_started_decision(manager, row, entry, journal, call):
    """A committed card can restore only its original local tool receipt."""
    import work_closing as closing
    import work_bridge
    rid, cid = entry["origin"]["run_id"], entry["origin"]["call_id"]
    start, = closing._events(journal, "tool_started", cid)
    output = next(e for e in reversed(journal) if e["kind"] == "model_output")
    _, answer = closing._pair(manager, rid, output, journal)
    block = work_bridge.direct_block(answer, cid, "coding_session", start["args"])
    _check(block and answer["stop_reason"] == "tool_use" and start["seq"] > output["seq"]
           and call.call_id == cid and start["tool"] == call.name == "coding_session"
           and start["args"] == call.input and start.get("idempotency_key") == decision_key(rid, cid)
           and len([b for b in answer["blocks"] if b["type"] in ("tool_use", "tool_use_fragment")]) == 1
           and entry["origin"]["request_sha256"] == work.digest(dict(tool="coding_session", args=block["input"]))
           and manager.status(rid)["outstanding_call_ids"] == [cid]
           and not closing._events(journal, "tool_result", cid), "decision recovery proof missing")
    return row["calls"][entry["origin"]["call_key"]]["receipt"]


def report_intent(row, revision):
    return next(e for e in reversed(row["history"][revision:])
                if e["action"] == "report" and e["report_state"] in {"queued", "refused"})


def confirm_closed(manager, row, journal, entry, *, archived=False):
    """Bind the current projection to a real delivery or an explicit, direct withdrawal."""
    import work_closing as closing
    import work_bridge
    rep = row.get("report")
    if not rep or not entry.get("report_required"):
        return
    _check(not pending(row) and rep["decision_revision"] == entry["revision"],
           "report acceptance required before closing")
    d = rep["delivery"]
    if state(row) == "accepted":
        _check(d["receipt"] == _confirmed_receipt(row),
               "missing outbox receipt")
    event = report_intent(row, entry["revision"])
    origin = event["origin"]
    rid, cid = origin["run_id"], origin["call_id"]
    start, = closing._events(journal, "tool_started", cid)
    result, = closing._events(journal, "tool_result", cid)
    output = next(e for e in reversed(journal) if e["kind"] == "model_output" and e["seq"] < start["seq"])
    _, answer = closing._pair(manager, rid, output, journal)
    block = work_bridge.direct_block(answer, cid, "coding_session", start["args"])
    _check((rid == entry["origin"]["run_id"] or (archived and private(manager.context(rid))))
           and block and result["seq"] > start["seq"]
           and start.get("idempotency_key") == replay_key(rid, cid)
           and start["tool"] == "coding_session" and start["args"]["task_id"] == row["root_id"]
           and origin["request_sha256"] == work.digest(dict(tool="coding_session", args=block["input"])),
           "report author changed")
    payload = json.loads(closing._result(manager, rid, result, "coding_session", cid))
    recorded = dict(state=state(row), revision=entry["revision"])
    if state(row) == "accepted":
        recorded["receipt"] = d["receipt"]
    # A previously uncertain ResultRef stays immutable after a late outbox acceptance.
    late = (state(row) == "accepted" and payload == dict(state="unknown", receipt=None,
                                                        revision=entry["revision"]))
    _check(late or work.digest(payload) == work.digest(recorded), "report ResultRef differs from card")
    choice = work._choice(start["args"]["work"])
    _check(choice["action"] == "report" and choice["revision"] == entry["revision"]
           and ((state(row) == "refused" and rep["cancel_reason"] == choice.get("cancel_reason"))
                or (state(row) == "accepted" and d["call_id"] == cid and d["run_id"] == rid)),
           "report receipt belongs to a different call")


def replay_key(rid, cid):
    return "linked-report-call:" + work.digest([rid, cid])


def execute(base, root, execution, ctx, raw, manager):
    import agent
    args = dict(action="work", task_id=root, work=raw)
    origin = work._identity(execution, ctx, "coding_session", args)
    req = request("coding_session", args, origin["call_id"])
    detached = admit(base, ctx, manager, req)
    choice = work._choice(raw)

    def accepted(receipt):
        # The decision and sending windows retain their card until release.
        # Any other reader needs its own evidence before returning the result,
        # including when reconcile has not yet written (or cannot write) the ACK.
        _check(receipt and (not d["receipt"] or d["receipt"] == receipt), "report receipt changed")
        if detached is not None and ctx.run_id not in (
                d["run_id"], row["history"][revision - 1]["origin"]["run_id"]):
            manager.append_event_once(
                ctx.run_id, "linked_report_read", replay_key(ctx.run_id, origin["call_id"]),
                reader=origin["call_id"], card_revision=row["revision"],
                binding=_read_binding(root, row["revision"], rep, origin["request_sha256"], receipt))
        return dict(state="accepted", receipt=receipt, revision=revision)

    def read_accepted(expected):
        # A crash can leave the projection ahead of the original ResultRef.
        # Preserve its structured unknown on I/O failure: confirm_closed can
        # then verify the exact late receipt, without rewriting that result.
        try:
            saved = agent._TELETHON["linked_report"](row, req, False)
        except (OSError, telegram_outbox.TelegramOutboxIntegrityError):
            if (ctx.run_id, origin["call_id"]) != (d["run_id"], d["call_id"]):
                raise
            return dict(state="unknown", receipt=None, revision=revision)
        receipt = check_entry(row, saved)
        _check(receipt == expected, "report receipt changed")
        return accepted(receipt)

    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        rep = row["report"]
        d = rep["delivery"]
        revision = rep["decision_revision"]
        _check(revision == choice["revision"] and work.last_decision(row)["revision"] == revision
               and ((row.get("claim") or {}).get("run_id") == ctx.run_id if detached is None
                    else not row.get("claim") and row["revision"] == detached), "stale report")
        if "cancel_reason" in choice:
            if state(row) == "refused":
                _check(report_intent(row, revision)["origin"] == origin
                       and rep["cancel_reason"] == choice["cancel_reason"], "different cancellation")
                return dict(state="refused", revision=revision)
            _check(state(row) in ("owed", "ready") and "report_text" not in choice,
                   "cannot cancel a dispatched report")
            rep["cancel_reason"] = text(choice["cancel_reason"])
            d.update(state="refused")
            save(row, base, origin)
            return dict(state="refused", revision=revision)
        _check(state(row) != "refused", "promise explicitly withdrawn")
        if "report_text" in choice:
            if rep["draft"]:
                _check(rep["draft"]["text"] == choice["report_text"], "report draft conflict")
            else:
                draft(row, choice["report_text"])
        _check(rep["draft"], "author report_text before sending")
        if state(row) == "accepted":
            return read_accepted(d["receipt"])
        source(base, row, manager)
        fresh = state(row) == "ready"
        if fresh:
            check_resets(manager, report_authors(row) | {ctx.run_id})
            if any(e.get("origin") == origin and e.get("report_state") == "ready"
                   for e in row["history"][revision:]):
                return dict(state="ready", error="held_before_intent", revision=revision)
            text(rep["draft"]["text"])
            # A rejected local identifier must not strand an immutable draft in unknown.
            try:
                for name in ("run_id", "call_id"):
                    telegram_outbox._strict_text(origin[name], name, maximum=256)
            except telegram_outbox.TelegramOutboxValidationError:
                raise work.Conflict("invalid outbox invocation identifier") from None
            d.update(state="queued", run_id=ctx.run_id, call_id=origin["call_id"], error=None)
            save(row, base, origin)
        dispatch = (state(row) == "queued" and d["call_id"] == origin["call_id"]
                    and d["run_id"] == ctx.run_id)
    # No card lock across the outbox lock, an await, or the wire.
    held = False
    error = "receipt_unconfirmed"
    try:
        entry = agent._TELETHON["linked_report"](row, req, dispatch)
        receipt = check_entry(row, entry)
    except OutboxConflict:
        receipt = None
        error = "outbox_conflict"
    except BeforeIntent:
        # Only the newly admitted call knows it never entered prepare_text.
        # An absent outbox row on crash recovery is never such evidence.
        receipt = None
        held = fresh and dispatch
    except Exception:
        # A failure reading authority or the journal is not a delivery receipt.
        receipt = None
    if receipt:
        result = accepted(receipt)
        try:
            reconcile(base, entry)
        except Exception:
            # The card is a projection. The authoritative receipt is immutable.
            # A later admission or the startup reconciler can retry the projection.
            pass
        return result
    with work.work_store._Lock(work._location(base, root)):
        current = work.read(base, root)
        now = current["report"]["delivery"]
        _check(now["idempotency_key"] == d["idempotency_key"], "report changed")
        if (held and current["revision"] == row["revision"] and now == d and now["state"] == "queued"):
            now.update(state="ready", error="held_before_intent", run_id=None, call_id=None)
            save(current, base, origin)
            return dict(state="ready", error="held_before_intent", revision=revision)
        if now["state"] == "queued" and now["run_id"] == ctx.run_id and now["call_id"] == origin["call_id"]:
            now.update(state="unknown", error=error)
            save(current, base, origin)
        elif now["state"] == "unknown" and error == "outbox_conflict" and now["error"] != error:
            now["error"] = error
            save(current, base, origin)
        result = dict(state=now["state"], receipt=now["receipt"], revision=revision)
        if now["error"] == "outbox_conflict":
            result["error"] = now["error"]
    if result["state"] == "accepted":
        # A concurrent reconciler won the race with an inconclusive first read.
        return read_accepted(result["receipt"])
    return result
