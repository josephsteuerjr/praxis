"""The model's local work card and the optional case views of my_agenda.

Offer these stock variants only in a run with work_cases.available(ctx).
The card service checks authority again on execution, including after resume.
"""
from __future__ import annotations

import json

import frame_language
import run_context
import tool_report
import work_store


def _field(kind: str, description: str, **constraints) -> dict:
    return {"type": kind, "description": description, **constraints}


TOOL = {
    "name": "work",
    "description": (
        "Keep a commitment across turns in this window. Use accept for a new case, show to read it, "
        "revise to change it, defer to wait, cancel to drop it, finish to record the result. "
        "Find open cases with my_agenda(view=work). This does not end the turn."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": _field("string", "Decision to record. Only show is read-only.",
                             enum=["accept", "revise", "defer", "cancel", "finish", "show"]),
            "work_id": _field("string", "Exact case ID, required except for accept."),
            "revision": _field("integer", "Current revision from show, required for revise, defer, cancel and finish."),
            "goal": _field("string", "What you commit to. Required for accept; editable with revise."),
            "next_move": _field("string", "Concrete next step. Required for accept; editable with revise or defer."),
            "wait_for": _field("string", "Return condition: ready by default on accept, manual to pause, time for a deadline, message or document for new input in this window. Required for defer and for revise during or after a return.",
                               enum=["ready", "time", "message", "document", "manual"]),
            "when": _field("string", "Absolute ISO 8601 date and time with time zone, for time or time_rule."),
            "time_rule": _field("string", "With message or document and when: either returns on input or deadline, even without input; both waits for both.",
                                enum=["either", "both"]),
            "report_required": _field("boolean", "Required for accept. Choose true if you owe a report to this window, false otherwise."),
            "slot": _field("string", "On accept, use distinct stable names for separate commitments from one message."),
            "reason": _field("string", "Reason for the decision. Required when sending an interim notice with defer."),
            "evidence": _field("string", "Required for finish: what did you observe that warrants closing the case?"),
            "report_text": _field("string", "Only if a report is owed. Exact text (up to 3800 UTF-16 code units): optional interim notice with defer, required final report with finish. Delivery needs confirmation."),
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

AGENDA_GROUPS = ('stop', 'decision', 'continue', 'waiting', 'paused', 'reconciliation', 'option', 'maintenance')

AGENDA = {
    "name": "my_agenda",
    "description": "Read your schedule with no arguments. Choose a view to inspect cases or runs without starting them.",
    "input_schema": {
        "type": "object",
        "properties": {
            "view": _field("string", "work: open cases you can access. runs: related runs with status in_doubt.",
                           enum=["work", "runs"]),
            "root": _field("string", "Exact ID (case-… or case:case-…) to inspect one case or filter its runs."),
            "cursor": _field("string", "Copy next from the same view and filter. If the selection changed, start over."),
            "limit": _field("integer", "Rows per page, 1 to 50. Default: 12.", minimum=1, maximum=50),
        },
        "required": [],
        "additionalProperties": False,
    },
}


def private_agenda(ctx):
    import work_cases
    return (work_cases.enabled() and isinstance(ctx, run_context.RunContext)
            and ctx.scope == 'owner' and ctx.principal_id == 'praxis:self'
            and not ctx.work_id and not ctx.forge_task_id and not ctx.work_alarm_id
            and ctx.origin_chat_id is None and ctx.delivery_chat_id is None and not ctx.origin_message_ids)


@frame_language.pinned
def extend_offer(by_name):
    """Only change the translated, per-turn copies, not the stock registry."""
    props = by_name.get('work', {}).get('input_schema', {}).get('properties', {})
    if 'wait_for' in props:
        props['wait_for']['enum'].extend(('forge', 'all'))
        fields = {'forge_task': {'type': 'string'}, 'forge_agent': {'type': 'string'}}
        props.update(fields, workers={'type': 'array', 'minItems': 2,
                     'description': frame_language.text('work.linked.workers'),
                     'items': {'type': 'object', 'additionalProperties': False,
                               'properties': fields, 'required': list(fields)}})
    agenda = by_name.get('my_agenda', {}).get('input_schema', {}).get('properties', {})
    if 'view' in agenda:
        agenda['view']['enum'].extend(('unified', 'reconciliation'))
        agenda['group'] = _field('string', frame_language.text('work.agenda.group'), enum=list(AGENDA_GROUPS))
        if private_agenda(run_context.current_run()):
            agenda['view']['enum'].remove('runs')
            agenda['view']['description'] = frame_language.text('work.agenda.private')
            agenda['root']['description'] = 'kind:id / id'
            agenda['run_prefix'] = _field('string', frame_language.text('work.agenda.run_prefix'))
        else:
            agenda['view']['description'] = frame_language.text('work.linked.agenda')
            agenda['root']['description'] = 'case-… / case:case-… / code-… / forge:code-…'


@frame_language.pinned
def hint() -> str:
    return frame_language.text("work.local.hint")


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def tool_work(**kwargs) -> str:
    return invoke("", **kwargs)


@frame_language.pinned
def invoke(call_id: str, /, **kwargs) -> str:
    """Use only the bound run and the dispatcher's call ID, never model overrides."""
    import work_cases

    ctx = run_context.current_run()
    props = TOOL["input_schema"]["properties"]
    try:
        if not work_cases.enabled():
            raise ValueError("disabled")
        if ctx is None:
            raise ValueError("unavailable")
        if kwargs.keys() - props.keys() - {'forge_task', 'forge_agent', 'workers'}:
            raise ValueError("fields")
        action = kwargs.pop("action", None)
        if action not in props["action"]["enum"]:
            raise ValueError("action")
        # Strict providers send null for every omitted option. False is an
        # explicit report decision, never the same thing as a missing choice.
        args = {key: value for key, value in kwargs.items() if value is not None}
        row = work_cases.execute(ctx, action, _call_id=call_id, **args)
    except (ValueError, work_store.WorkConflict) as exc:
        code = str(exc)
        hint_code = "unavailable" if code in ("case_not_owner_chat", "case_source_unavailable") else code
        key = "work.local.error." + hint_code
        if key not in frame_language.catalog(frame_language.language()):
            key = "work.local.error.check"
        tool_report.note(outcome="refused")
        return _json({"ok": False, "error": code, "hint": frame_language.text(key)})
    # The operation succeeded. A report in state ready is not a delivery receipt.
    tool_report.note(outcome="ok", target=row["id"])
    return _json({**row, "ok": True})
