"""Model hand and a read-only agenda for authored continuity cases."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import run_context
import work_cases
import work_store


def _field(kind: str, description: str, **constraints) -> dict:
    return {"type": kind, "description": description, **constraints}


TOOL = {
    "name": "work",
    "description": (
        "Carry work across turns. Use accept for an actual commitment (goal and next_move), "
        "show to inspect its exact revision, revise to change it, defer to wait, "
        "cancel to drop it, or finish with evidence. Read my_agenda to find open cases. "
        "Ordinary work needs no Forge task. This hand does not end the current turn."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": _field("string", "Decision to record; show only reads.",
                             enum=["accept", "revise", "defer", "cancel", "finish", "show"]),
            "work_id": _field("string", "Exact case ID, required except for accept."),
            "revision": _field("integer", "Observed revision, required for revise/defer/cancel/finish."),
            "goal": _field("string", "What I am taking responsibility for; accept or revise."),
            "next_move": _field("string", "Next action or a question to revisit; required on accept."),
            "wait_for": _field("string", "When to return. Manual does not wake. Required on defer; accept defaults to ready. Use forge for one direct worker or all for a single return when every selected worker ends, even on failure.",
                               enum=["ready", "time", "message", "document", "manual", "forge", "all"]),
            "when": _field("string", "Absolute ISO-8601 time with timezone, for wait_for=time or a DM time_rule."),
            "time_rule": _field("string", "With message/document and when: either returns on input or deadline (possibly without input); both waits for input AND time. Facts are frozen at reservation, not the Telegram timestamp.", enum=["either", "both"]),
            "reply_to": _field("integer", "Telegram DM: optional exact reply filter for the first new message/downloaded document after arming. Without a filter any matching incoming in this DM counts."),
            "forge_task": _field("string", "Exact existing unlinked Forge task for wait_for=forge."),
            "forge_agent": _field("string", "Exact direct Forge participant for wait_for=forge."),
            "workers": _field("array", "Only for wait_for=all: two or more distinct direct workers of this case or its accepting run, excluding linked work.",
                              minItems=2, items={
                                  "type": "object", "additionalProperties": False,
                                  "properties": {"forge_task": {"type": "string"}, "forge_agent": {"type": "string"}},
                                  "required": ["forge_task", "forge_agent"],
                              }),
            "personal": _field("boolean", "Set true on accept for my own work without a human source."),
            "report_required": _field("boolean", "On accept in the original eligible human DM, choose true for an owed report or false for none. Do not omit."),
            "slot": _field("string", "Stable name on accept to distinguish multiple commitments from one source."),
            "reason": _field("string", "Why I am making this decision."),
            "evidence": _field("string", "On finish, name the observed result that supports closing this case."),
            "report_text": _field("string", "On defer with reason, an interim notice; on finish, the exact report if owed. The case stays verifying until delivery is confirmed."),
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


_ACCEPT = TOOL['input_schema']['properties']
COMMITMENT = _field('object', 'Optional NEW case. Register before sending; on transport failure the case '
                    'remains. Never use to duplicate linked work. Omit for an ordinary reply.',
                    additionalProperties=False, required=['goal', 'next_move', 'report_required'],
                    properties={**{k: _ACCEPT[k] for k in ('goal', 'next_move', 'report_required', 'slot', 'when')},
                                'wait_for': _field('string', 'After this turn (default) or at when.',
                                                   enum=['ready', 'time'])})


def offer_reply(tool, linked):
    schema = tool['input_schema']
    props = dict(schema['properties'], commitment=COMMITMENT)
    if linked:
        props['linked_task_id'] = _field('string', 'Instead of commitment: verify the owed report and an '
                                         'armed return of this turn’s linked Forge root before sending.')
    return dict(tool, input_schema=dict(schema, properties=props))


class Changed(ValueError):
    """The previously selected commitment is no longer a basis for a new send."""


def reply_id(ctx, args):
    """Identity from the original call only. A late ACK is not a new registration."""
    if args.get('linked_task_id') is not None:
        return args['linked_task_id']
    if isinstance(choice := args.get('commitment'), dict):
        return work_cases.case_id(ctx, choice.get('slot') if choice.get('slot') is not None else '')
    return None


def check_reply(base, ctx, call, args, *, register=False):
    """Register once before outbox preparation. The wire path can only read."""
    import work_exit
    import work_dispatch
    import work_lifecycle as linked
    import work_reporting
    from tool_offerings import without_nulls

    if (not work_exit.enabled() or not work_exit._conversation(ctx) or not call
            or ctx.origin_chat_id != ctx.delivery_chat_id):
        raise ValueError('need the original conversation and a durable reply with decision-v1')
    if not work_dispatch.returns_enabled():
        raise ValueError('automatic returns paused')
    commitment, linked_task_id = args.get('commitment'), args.get('linked_task_id')
    if linked_task_id is not None:
        if (commitment is not None or not linked.enabled() or not isinstance(linked_task_id, str)
                or not linked.ROOT.fullmatch(linked_task_id)):
            raise ValueError('supply only linked_task_id for an accepted Forge case')
        row = linked.read(base, linked_task_id)
        if (not row or not linked.admit(row, ctx) or row['source_run'] != ctx.run_id
                or work_reporting.state(row) != 'owed' or row['report']['decision_revision']
                or not work_exit._route(base, row, strict_schedule=True, recheck=not register)):
            raise Changed('check the original Forge promise and arm its return first')
        return f'[work] {linked_task_id}: возврат проверен, отчёт остаётся за тобой.'
    if (not isinstance(commitment, dict) or not commitment.keys() <= COMMITMENT['properties'].keys()
            or type(commitment.get('report_required')) is not bool):
        raise ValueError('commitment needs goal, next_move and explicit report_required')
    choice = without_nulls(commitment)
    mode = choice.get('wait_for', 'ready')
    if mode not in COMMITMENT['properties']['wait_for']['enum']:
        raise ValueError('choose ready or time')
    if register:
        row = work_cases.execute(ctx, 'accept', _call_id=call, **choice)
    else:
        row = work_cases.execute(ctx, 'show', work_id=reply_id(ctx, args))
    c = row['continuity']
    if (c['source']['run_id'] != ctx.run_id or c['source']['call_id'] != call
            or c['accept_sha256'] != work_cases._digest(['accept', choice])
            or row['revision'] != 1 or row['status'] not in ('ready', 'waiting') or row['frozen_by_her']):
        raise Changed(f"{row['id']}: existing or changed case; inspect with work(show)")
    return (f"[work] {row['id']} revision={row['revision']} wait_for={mode} "
            f"report_required={str(c['report_required']).lower()}. Дело записано независимо от доставки.")


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def tool_work(**kwargs) -> str:
    return invoke("", **kwargs)


def invoke(call_id: str, /, **kwargs) -> str:
    """Use only the bound run and, if supplied by the dispatcher, its call ID."""
    ctx = run_context.current_run()
    props = TOOL["input_schema"]["properties"]
    try:
        if not work_cases.enabled():
            raise ValueError("continuity is off")
        if ctx is None:
            raise ValueError("no durable run is bound")
        if set(kwargs) - props.keys():
            raise ValueError("unknown work arguments; use the work schema")
        action = kwargs.pop("action", None)
        if action not in props["action"]["enum"]:
            raise ValueError("choose accept, revise, defer, cancel, finish or show")
        args = {key: value for key, value in kwargs.items() if value is not None}
        if call_id:
            args["_call_id"] = call_id
        import work_exit
        if (work_exit.enabled() and ctx.work_id and ctx.work_id == args.get('work_id')
                and action in ('finish', 'cancel', 'defer', 'revise')):
            import agent
            work_exit.before_seal(agent.BASE, ctx, agent._runs(), ctx.work_id)
        row = work_cases.execute(ctx, action, **args)
    except (ValueError, work_store.WorkConflict) as exc:
        return _json({"ok": False, "error": str(exc)})
    notice = {}
    if work_exit.enabled() and (action in ('finish', 'cancel') or row['continuity']['wait_for'] == 'manual'):
        notice['return_warning'] = work_exit.WARNING
    return _json({**row, "ok": True, **notice})


def _brief(value: str, limit: int = 240) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def agenda() -> str:
    """An explicit overview; each row is re-read under this run's show authority."""
    ctx = run_context.current_run()
    if ctx is None or not work_cases.enabled():
        return ""
    items = []
    for candidate in work_cases.rows():
        try:
            row = work_cases.execute(ctx, "show", work_id=candidate["id"])
        except ValueError:
            continue  # Not visible in the bound run, or no longer a case.
        if row["status"] in work_store.TERMINAL:
            continue
        case = row["continuity"]
        summary = {"id": row["id"], "revision": row["revision"], "status": row["status"],
                   "goal": _brief(row["goal"]), "next_move": _brief(case["next_move"]),
                   "wait_for": case["wait_for"], "personal": case["personal"],
                   "report_required": case["report_required"], "input_received": bool(case['event'])}
        if row.get('blocker'):
            summary['blocker'] = _brief(row['blocker'])
        if case['wait_for'] == 'all':
            summary['worker_count'] = len(case['workers'])
        if case.get('time_rule'):
            summary['time_rule'] = case['time_rule']
        if case["when"] or case.get('time_rule'):
            summary["when"] = datetime.fromtimestamp(case["when"], timezone.utc).isoformat()
        if case["report"]:
            summary["report_state"] = case["report"]["state"]
        items.append(summary)
    return "\nПродолжающиеся дела (work):\n" + _json({"work": items}) if items else ""
