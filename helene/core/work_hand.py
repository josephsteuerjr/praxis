"""The model's local work card and the optional case views of my_agenda.

The private desk replaces the conversation schema only in a personal hour or
its reserved return. Both stores check authority again on execution.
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
            "next_move": _field("string", "Next step or a question to revisit. Required for accept; editable with revise or defer."),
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


def desk_access(ctx) -> bool:
    """Do not advertise the hand on a stale reservation or while disabled."""
    import work_cases
    import work_desk
    return (work_cases.enabled() and work_desk.private(ctx)
            and (not ctx.work_id or work_desk.authorized(ctx.work_id, ctx.run_id)))


@frame_language.pinned
def desk_hint() -> str:
    ctx = run_context.current_run()
    if not desk_access(ctx):
        return ''
    if ctx.work_id:
        return frame_language.text('work.desk.return', wid=ctx.work_id)
    return frame_language.text('work.desk.hint')


@frame_language.pinned
def desk_purpose(name: str) -> str:
    """Called for the exact per-turn variant, including deferred tools."""
    import work_desk
    if not work_desk.private(run_context.current_run()):
        return ''
    return frame_language.text('work.desk.purpose' if name == 'work' else 'work.desk.agenda_purpose')


def _desk_offer(tool, focused):
    # Start from an allowlist. Newly added conversation options must not turn
    # into promises of delivery (or a way to start workers) on a personal desk.
    text = frame_language.text
    tool['description'] = text('work.desk.description')
    schema = tool['input_schema']
    original = schema['properties']
    props = {
        'action': dict(original['action'], enum=['show', 'revise', 'defer', 'cancel', 'finish']),
        'work_id': _field('string', text('work.desk.focus_id' if focused else 'work.desk.work_id')),
        'revision': original['revision'],
        'label': _field('string', text('work.desk.label'), maxLength=240),
    }
    if focused:
        schema['required'] = ['action', 'work_id']
    else:
        tool['description'] += ' ' + text('work.desk.leave')
        props['action']['enum'].insert(0, 'leave')
        place = {key: {'type': 'string'} for key in ('source', 'text', 'author', 'note_id')}
        place.update(start={'type': 'integer'}, end={'type': 'integer'})
        props['places'] = _field('array', text('work.desk.places'), items={
            'type': 'object', 'additionalProperties': False, 'properties': place})
        props['slot'] = _field('string', text('work.desk.slot'))
    props.update(wait_for=_field('string', text('work.desk.wait_for'), enum=['manual', 'time', 'ready']),
                 when=_field('string', text('work.desk.when')),
                 reason=_field('string', text('work.desk.reason')), evidence=original['evidence'])
    schema['properties'] = props


_REPLY_FIELDS = ('goal', 'next_move', 'report_required', 'slot', 'when')
_REPLY_MODES = ('ready', 'time')


def _offer_reply(reply, fields):
    # The work schema was already localized. Do not mutate it or inherit new
    # decisions, worker handles or manual waits in a send-time commitment.
    import work_lifecycle
    text = frame_language.text
    props = {k: fields[k] for k in _REPLY_FIELDS}
    props['wait_for'] = _field('string', text('work.reply.wait'), enum=list(_REPLY_MODES))
    target = reply['input_schema']['properties']
    target['commitment'] = _field('object', text('work.reply.commitment'), additionalProperties=False,
                                  required=['goal', 'next_move', 'report_required'], properties=props)
    if work_lifecycle.enabled():
        target['linked_task_id'] = _field('string', text('work.reply.linked'))


@frame_language.pinned
def extend_offer(by_name, *, channel=None):
    """Only change the translated, per-turn copies, not the stock registry."""
    import work_desk
    ctx = run_context.current_run()
    desk = work_desk.private(ctx)
    props = by_name.get('work', {}).get('input_schema', {}).get('properties', {})
    if desk and 'work' in by_name:
        _desk_offer(by_name['work'], bool(ctx.work_id))
    elif 'wait_for' in props:
        import work_exit
        if 'reply' in by_name and work_exit.reply_available(ctx, channel):
            _offer_reply(by_name['reply'], props)
        props['wait_for']['enum'].extend(('forge', 'all'))
        fields = {'forge_task': {'type': 'string'}, 'forge_agent': {'type': 'string'}}
        props.update(fields, workers={'type': 'array', 'minItems': 2,
                     'description': frame_language.text('work.linked.workers'),
                     'items': {'type': 'object', 'additionalProperties': False,
                               'properties': fields, 'required': list(fields)}})
    agenda = by_name.get('my_agenda', {}).get('input_schema', {}).get('properties', {})
    if 'view' in agenda:
        if desk and ctx.work_id:
            # The return is scoped to one item; it is not a personal hour.
            agenda.pop('root')
            agenda['view'] = _field('string', frame_language.text('work.desk.focus_views'), enum=['day', 'shelf'])
            by_name['my_agenda']['description'] = frame_language.text('work.desk.agenda_purpose')
            return
        agenda['view']['enum'].extend(('unified', 'reconciliation'))
        agenda['group'] = _field('string', frame_language.text('work.agenda.group'), enum=list(AGENDA_GROUPS))
        if private_agenda(ctx):
            agenda['view']['enum'].remove('runs')
            agenda['view']['description'] = frame_language.text('work.agenda.private')
            if desk:
                agenda['view']['enum'].extend(('day', 'shelf'))
                agenda['view']['description'] += ' ' + frame_language.text('work.desk.views')
            agenda['root']['description'] = 'kind:id / id'
            agenda['run_prefix'] = _field('string', frame_language.text('work.agenda.run_prefix'))
        else:
            agenda['view']['description'] = frame_language.text('work.linked.agenda')
            agenda['root']['description'] = 'case-… / case:case-… / code-… / forge:code-…'


@frame_language.pinned
def hint() -> str:
    return frame_language.text("work.local.hint")


def reply_id(ctx, args):
    """The original selection, even if a late receipt follows a withdrawal."""
    import work_cases
    if args.get('linked_task_id') is not None:
        return args['linked_task_id']
    if isinstance(choice := args.get('commitment'), dict):
        return work_cases.case_id(ctx, choice.get('slot') or '')
    return None


@frame_language.pinned
def check_reply(base, ctx, call, args, *, register=False):
    """Register once. A transport's final admission can only read the original choice."""
    import work_cases as cases
    import work_exit
    import work_lifecycle as linked
    import work_reporting
    from tool_offerings import without_nulls

    if (not work_exit.enabled() or not call or getattr(ctx, 'kind', '') != 'chat_turn'
            or ctx.origin_chat_id != ctx.delivery_chat_id):
        raise ValueError('unavailable')
    commitment, root = args.get('commitment'), args.get('linked_task_id')
    if root is not None:
        if (commitment is not None or not linked.enabled() or not isinstance(root, str)
                or not linked.ROOT.fullmatch(root)):
            raise ValueError('reply_link')
        row = linked.read(base, root)
        if (not row or not linked.admit(row, ctx) or row['source_run'] != ctx.run_id
                or work_reporting.state(row) != 'owed' or row['report']['decision_revision']
                or row['report']['promise']['source'] != cases._source(ctx)
                or not work_exit._route(base, row, strict_schedule=True, recheck=not register)):
            raise ValueError('reply_route')
        return frame_language.text('work.reply.checked', wid=root)
    if (not isinstance(commitment, dict) or commitment.keys() - set(_REPLY_FIELDS) - {'wait_for'}
            or type(commitment.get('report_required')) is not bool):
        raise ValueError('reply_choice')
    choice = without_nulls(commitment)
    mode = choice.get('wait_for', 'ready')
    if mode not in _REPLY_MODES:
        raise ValueError('reply_wait')
    if register:
        row = cases.execute(ctx, 'accept', _call_id=call, **choice)
    else:
        row = cases.execute(ctx, 'show', work_id=reply_id(ctx, args))
    c = row['continuity']
    if (c['source']['run_id'] != ctx.run_id or c['source']['call_id'] != call
            or c['accept_sha256'] != cases._digest(['accept', choice]) or row['revision'] != 1
            or row['status'] not in ('ready', 'waiting') or row['frozen_by_her']):
        raise ValueError('reply_changed')
    return frame_language.text('work.reply.saved', wid=row['id'], revision=row['revision'],
                               mode=mode, report=str(c['report_required']).lower())


@frame_language.pinned
def reply_refusal(exc):
    key = 'work.local.error.' + str(exc)
    if key not in frame_language.catalog(frame_language.language()):
        key = 'work.local.error.check'
    return frame_language.text('work.reply.refused', hint=frame_language.text(key))


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def tool_work(**kwargs) -> str:
    return invoke("", **kwargs)


@frame_language.pinned
def invoke(call_id: str, /, **kwargs) -> str:
    """Use only the bound run and the dispatcher's call ID, never model overrides."""
    import work_cases
    import work_desk

    ctx = run_context.current_run()
    desk = work_desk.private(ctx)
    props = TOOL["input_schema"]["properties"]
    try:
        if not work_cases.enabled():
            raise ValueError("disabled")
        if ctx is None:
            raise ValueError("unavailable")
        if desk:
            # Never fall through to work_cases, even for an old resumed call.
            if kwargs.keys() & {'ctx', 'call_id', '_call_id'}:
                raise ValueError('fields')
            action = kwargs.pop('action', None)
            row = work_desk.invoke(ctx, action, _call_id=call_id, **kwargs)
            value = work_desk.line(row)
            tool_report.note(outcome='ok')  # no private identifier in the journal
            return value
        if kwargs.keys() - props.keys() - {'forge_task', 'forge_agent', 'workers'}:
            raise ValueError("fields")
        action = kwargs.pop("action", None)
        if action not in props["action"]["enum"]:
            raise ValueError("action")
        # Strict providers send null for every omitted option. False is an
        # explicit report decision, never the same thing as a missing choice.
        args = {key: value for key, value in kwargs.items() if value is not None}
        import work_exit
        if (work_exit.enabled() and ctx.work_id and args.get('work_id') == ctx.work_id
                and action in ('finish', 'cancel', 'defer', 'revise')):
            import agent
            work_exit.before_seal(agent.BASE, ctx, agent._runs(), ctx.work_id)
        row = work_cases.execute(ctx, action, _call_id=call_id, **args)
    except (ValueError, work_store.WorkConflict) as exc:
        code = str(exc)
        hint_code = "unavailable" if code in ("case_not_owner_chat", "case_source_unavailable") else code
        if desk:
            # Only protocol codes, never paths or payloads from a parser error.
            if not code.isidentifier() or not code.isascii():
                code = 'unavailable'
            hint_code = {'action': 'fields', 'closed': 'desk_closed'}.get(code, code)
        key = "work.local.error." + hint_code
        if key not in frame_language.catalog(frame_language.language()):
            key = "work.local.error.check"
        tool_report.note(outcome="refused")
        return _json({"ok": False, "error": code, "hint": frame_language.text(key)})
    # The operation succeeded. A report in state ready is not a delivery receipt.
    tool_report.note(outcome="ok", target=row["id"])
    result = {**row, "ok": True}
    if work_exit.enabled() and (action in ('finish', 'cancel') or row['continuity']['wait_for'] == 'manual'):
        result['return_warning'] = work_exit.warning()
    return _json(result)
