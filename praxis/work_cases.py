"""Explicit ordinary work. TASK.md owns both the decision and its replay key.

No text inference, timer, Forge start or send. The accepting conversation is
provenance, not an executing run: one turn can take on several different jobs.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
import re

from core.secrets import credential_floor
from core.file_state import sync_directory
from run_context import RunContext
import run_manager
import work_store as store


_WAIT = {'wait_for', 'when', 'time_rule', 'reply_to', 'forge_task', 'forge_agent', 'workers'}
_MOVE = _WAIT | {'next_move', 'reason'}
_EDIT = {'work_id', 'revision', 'reason'}
_FIELDS = {
    'accept': _MOVE | {'goal', 'slot', 'personal', 'report_required'},
    'revise': _EDIT | _MOVE | {'goal'}, 'defer': _EDIT | _MOVE | {'report_text'},
    'finish': _EDIT | {'evidence', 'report_text'}, 'cancel': _EDIT,
    'show': {'work_id'},
}


def enabled() -> bool:
    return os.getenv('PRAXIS_CONTINUITY') == '1'


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _valid(row, wid):
    return (row and row.get('id') == wid and row.get('schema') == store.SCHEMA
            and row.get('kind') == 'continuity' and row.get('status') in store.STATUSES
            and type(row.get('revision')) is int and row['revision'] > 0
            and isinstance(row.get('continuity'), dict)
            and isinstance(row['continuity'].get('source'), dict))


def rows() -> list[dict]:
    if not enabled():
        return []
    result = []
    for wid in store.task_ids():
        if not wid.startswith('case-'):
            continue  # Observing an incoming message needn't read unrelated cards.
        row = store.card(wid, include_body=False)
        if _valid(row, wid) and row['status'] not in store.TERMINAL:
            result.append(row)
    return sorted(result, key=lambda r: str(r.get('created_at') or ''))


def _save(row, body, before, action, **decision):
    """Keep the ordinary journal contract; the atomic card alone authorizes effects."""
    wid, c = row['id'], row['continuity']
    row.update(revision=row['revision'] + 1, updated_at=store._now())
    if row['status'] in store.TERMINAL:
        row['closed_at'] = row['updated_at']
    payload = store._dump(row, body).encode()
    _check(enabled(), 'continuity disabled')
    store._append(wid, 'intent', action=action, revision=row['revision'], from_status=before,
                  to_status=row['status'], wait_for=c['wait_for'], when=c['when'],
                  message_id=c['event'].get('message_id'), claim_run=c['claim'].get('run_id'),
                  report_state=c['report'].get('state'), **decision)
    run_manager._atomic_bytes(store._dir(wid) / 'TASK.md', payload)
    # Wire admission and withdrawal are both durable decisions. Neither can
    # return success before the replacement name is synced under the card lock.
    sync_directory(store._dir(wid))
    store._append(wid, 'committed', revision=row['revision'])
    return row


def update(work_id, fn) -> dict:
    """Dispatch/delivery: test the exact preconditions inside fn, raise to abort."""
    directory = store._dir(work_id)
    _check(enabled() and (directory / 'TASK.md').is_file(), 'continuity case unavailable')
    with store._Lock(directory):
        row = store.card(work_id)
        _check(_valid(row, work_id) and store.is_open_card(row, work_id), 'case unavailable or closed')
        body, before = row.pop('body'), row['status']
        fn(row)
        _check(_valid(row, work_id), 'invalid case update')
        return _save(row, body, before, 'update')


def _worker_group(workers):
    _check(isinstance(workers, list) and len(workers) >= 2, 'all needs at least two workers')
    seen = set()
    for member in workers:
        _check(isinstance(member, dict) and member.keys() == {'forge_task', 'forge_agent'}
               and all(isinstance(v, str) and v.strip() and '\x00' not in v and not credential_floor(v)
                       for v in member.values()), 'each worker needs only forge_task and forge_agent')
        pair = member['forge_task'], member['forge_agent']
        _check(pair not in seen, 'duplicate Forge worker')
        seen.add(pair)
    return workers


def forge_workers(c) -> list[dict]:
    """Selection in declaration order. No polling, including for the agenda."""
    if c['wait_for'] == 'all':
        return _worker_group(c.get('workers'))
    if c['wait_for'] == 'forge':
        return [dict(forge_task=c['forge_task'], forge_agent=c['forge_agent'])]
    return []


def forge_receipt(row) -> dict | None:
    """None: invalid selection. {}: pending. Otherwise one exact, complete event.

    Never attach the source as an executor. Check ownership even after a pending
    member: one slow child cannot authorize another case's worker. Contradictory
    evidence raises forge.FocusChildConflict instead of looking like a pending child.
    """
    import forge
    c = row['continuity']
    view = dict(row, run_ids=[*row['run_ids'], c['source']['run_id']])
    receipts = []
    for member in forge_workers(c):
        tid, aid = member['forge_task'], member['forge_agent']
        found = forge.observe_focus_child(view, tid, aid, strict=True)
        if (found is None or (task := forge.get(tid)) is None or task.get('linked_work')
                or task.get('coordinator_task_id') or task.get('self_review')
                or (store._root() / 'linked' / tid).exists()):
            return None
        receipts.append(found)
    if not receipts:
        return None
    if not all(receipts):
        return {}
    return receipts[0] if c['wait_for'] == 'forge' else {'receipts': receipts}


def _arm(row, args):
    c = row['continuity']
    mode = args.get('wait_for', 'ready')
    import work_exit
    if mode == 'manual' and work_exit.enabled():
        _check(c['reason'].strip(), 'manual needs reason. ' + work_exit.WARNING)
    if mode == 'ready' and work_exit.enabled() and c.get('claim'):
        _check(args.get('next_move'), 'ready needs an explicit next_move on return')
    _check(mode in ('ready', 'manual', 'time', 'message', 'document', 'forge', 'all'), 'invalid wait_for')
    c.pop('workers', None)
    c.pop('time_rule', None)
    c.pop('timed_return', None)
    c.pop('lost_worker', None)
    c.pop('forge_conflict', None)
    c.update(wait_for=mode, when=0, reply_to=0, forge_task='', forge_agent='')
    allowed = {'wait_for'}
    if mode in ('message', 'document') and 'time_rule' in args:
        allowed.add('time_rule')
        _check(args['time_rule'] in ('either', 'both'), 'choose either or both for a timed DM wait')
        c['time_rule'] = args['time_rule']
    if mode == 'time' or 'time_rule' in c:
        allowed.add('when')
        _check('when' in args, 'time requires when with timezone')
        try:
            when = datetime.fromisoformat(args['when'].replace('Z', '+00:00'))
            _check(when.tzinfo is not None, 'timezone required')
            c['when'] = when.timestamp()
        except (ValueError, OverflowError, OSError):
            raise ValueError('when must be an ISO datetime with timezone') from None
    if mode in ('message', 'document'):
        allowed.add('reply_to')
        source = c['source']
        _check(source['kind'] == 'chat_turn' and source['message_ids']
               and source['chat_id'] == source['principal_id'] and source['chat_id'].isdecimal(),
               'message and document waits require a Telegram DM')
        c['reply_to'] = args.get('reply_to', 0)
        _check(type(c['reply_to']) is int and c['reply_to'] >= 0, 'invalid reply_to')
    elif mode in ('forge', 'all'):
        if mode == 'forge':
            allowed.update(('forge_task', 'forge_agent'))
            c.update(forge_task=args.get('forge_task', ''), forge_agent=args.get('forge_agent', ''))
        else:
            allowed.add('workers')
            c['workers'] = args.get('workers')
        used = {tuple(pair) for pair in c['consumed_forge']}
        _check(all((m['forge_task'], m['forge_agent']) not in used for m in forge_workers(c))
               and forge_receipt(row) is not None, 'name unused direct Forge workers of this case')
    _check(not (args.keys() & (_WAIT - allowed)), 'wait fields do not match wait_for')
    row.update(status='ready' if mode == 'ready' else 'waiting', blocker='')


def input_due(c, received, now):
    """Use a single observation cut for a DM return, including a clean retry."""
    _check(not c['event'] or received, 'mismatched DM input')
    fixed = c.get('timed_return')
    if fixed is not None:
        _check(isinstance(fixed, dict) and 'time_rule' in c and type(fixed.get('as_of')) in (int, float)
               and fixed.get('received') is bool(received) and fixed.get('elapsed') is (c['when'] <= fixed['as_of']),
               'inconsistent DM reservation')
        now = fixed['as_of']
    if 'time_rule' not in c:
        return bool(received)
    _check(c['time_rule'] in ('either', 'both'), 'invalid timing rule')
    elapsed = c['when'] <= now
    due = (received or elapsed) if c['time_rule'] == 'either' else (received and elapsed)
    _check(fixed is None or due, 'unmet reserved wait')
    return due


def report_dm(ctx):
    """Original ordinary Telegram DM, never deduced from the wording of the task."""
    chat = str(ctx.origin_chat_id or '')
    return (ctx.kind == 'chat_turn' and ctx.scope in ('owner', 'family', 'known')
            and bool(re.fullmatch('[1-9][0-9]{0,18}', chat)) and int(chat) < 1 << 63
            and chat == ctx.principal_id and ctx.delivery_chat_id == chat)


REPORT_CHOICE = ('Choose report_required=true to report the result or a blocker to this DM, '
                 'or false if no reply is owed. No new work started. A reminder is not a report.')


def _new(ctx, wid, args, call):
    personal, report = args.get('personal', False), args.get('report_required', False)
    chat, ids = str(ctx.origin_chat_id or ''), list(ctx.origin_message_ids)
    _check(type(personal) is bool and type(report) is bool, 'explicit boolean required')
    _check(all(type(mid) is int and mid > 0 for mid in ids), 'invalid source message')
    _check(personal or (chat and ids and ctx.principal_id != 'praxis:self'),
           'no human source; use personal=true for your own work')
    if not personal and report_dm(ctx):
        _check('report_required' in args, REPORT_CHOICE)
    if report:
        _check(not personal and report_dm(ctx), 'report needs the original Telegram DM')
    _check('goal' in args and 'next_move' in args, 'accept needs goal and next_move')
    source = dict(run_id=ctx.run_id, call_id=call, kind=ctx.kind, scope=ctx.scope, chat_id=chat,
                  message_ids=ids, principal_id=ctx.principal_id)
    c = dict(source=source, slot=args.get('slot', ''), personal=personal, report_required=report,
             next_move=args['next_move'], reason=args.get('reason', ''), cursor=max(ids, default=0),
             event={}, claim={}, report={}, decisions={}, consumed_forge=[])
    if 'report_required' in args:
        c['reporting_choice'] = report
    row = dict(schema=store.SCHEMA, kind='continuity', id=wid, revision=0, phase='execute',
               goal=args['goal'], origin='work.accept', created_at=store._now(), continuity=c,
               run_ids=[], dod=[], evidence=[], blocker='', wake={}, desire_id='', attempts=0,
               last_attempt='', frozen_by_her=False)
    _arm(row, args)
    return row


def _admit(ctx, row, wid):
    _check(_valid(row, wid), 'case unavailable')
    c = row['continuity']
    src = c['source']
    _check((ctx.scope == 'owner' and ctx.principal_id == 'praxis:self') or
           (ctx.scope == src['scope'] and ctx.principal_id == src['principal_id']
            and str(ctx.origin_chat_id or '') == src['chat_id']
            and (not c['personal'] or ctx.run_id == src['run_id'])), 'case unavailable')


def _decide(ctx, row, action, args):
    c = row['continuity']
    import work_exit
    withdrawing = action == 'cancel' and c['report'].get('state') in ('ready', 'queued')
    if work_exit.enabled() and action == 'cancel':
        _check(args.get('reason', '').strip(), 'cancel needs reason. ' + work_exit.WARNING)
        _check(withdrawing or not c['report_required'],
               'report still owed; use finish with evidence and report_text or defer')
    _check(row['status'] not in store.TERMINAL and (withdrawing or (not c['report'] and row['status'] != 'verifying')),
           'case closed or handed to delivery')
    _check(type(args.get('revision')) is int and args['revision'] == row['revision'],
           'current integer revision required; show the case first')
    if ctx.work_id:
        _check(ctx.work_id == row['id'] and c['claim'].get('run_id') == ctx.run_id,
               'return no longer owns this case')
    if withdrawing and 'notice_revision' in c['report'] and work_exit.enabled():
        # Withdraw just this transmission. The author, reason and trigger of
        # the defer (including an input that already arrived) are still live.
        from work_delivery import withdraw_notice
        withdraw_notice(row, ctx.run_id, args['reason'])
        return
    c['reason'] = args.get('reason', '')
    if action in ('revise', 'defer'):
        _check('wait_for' in args or (action == 'revise' and ('next_move' in args or 'goal' in args)),
               'name the new wait_for, goal or next_move')
        _check('wait_for' in args or not (args.keys() & _WAIT), 'supply wait_for with its fields')
        _check('wait_for' in args or not (c.get('timed_return') or ctx.work_id or c.get('last_run')
                                         or c.get('lost_worker') or c.get('forge_conflict')),
               'choose a new wait_for after a return; use manual if no new wake is needed')
        row['goal'] = args.get('goal', row['goal'])
        c['next_move'] = args.get('next_move', c['next_move'])
        if c['wait_for'] in ('forge', 'all') and c['event']:
            _check('wait_for' in args, 'choose a new wait_for after a Forge receipt')
            c['consumed_forge'].extend([m['forge_task'], m['forge_agent']] for m in forge_workers(c))
        if 'wait_for' in args:
            ids = ctx.origin_message_ids if ctx.origin_chat_id == c['source']['chat_id'] else ()
            c['cursor'] = max(c['cursor'], c['event'].get('message_id', 0), *ids)
            c.update(event={}, last_run={})
            _arm(row, args)
        else:
            row.update(status='ready' if c['wait_for'] == 'ready' else 'waiting', blocker='')
        prior = c['claim'].get('run_id')
        if prior and prior != ctx.run_id and prior in row['run_ids']:
            # Never implicitly supersede an attached, possibly paused executor.
            # Preserve the correction and surface the exact prior for review.
            row.update(status='blocked', blocker=f'{prior}: superseded return; check it before rearming')
        if 'report_text' in args:
            from work_delivery import validate_text
            _check(c['report_required'] and c['reason'].strip() and row['status'] != 'blocked',
                   'a blocker notice needs a report promise, reason and uncontested wait')
            validate_text(args['report_text'])
            # The new wait and authored notice are atomic. A receipt releases
            # this wait, not the separate obligation to deliver the final result.
            c['report'] = dict(state='ready', text=args['report_text'], notice_revision=row['revision'] + 1)
            row.update(status='verifying', phase='deliver')
    elif action == 'finish':
        _check('evidence' in args, 'finish needs evidence')
        row['evidence'].append(args['evidence'])
        if c['report_required']:
            from work_delivery import validate_text
            text = args.get('report_text', '')
            validate_text(text)
            c['report'] = dict(state='ready', text=text)
            row.update(status='verifying', phase='deliver')
        else:
            _check('report_text' not in args, 'case has no report obligation')
            row['status'] = 'done'
    else:
        if withdrawing:
            c['report']['state'] = 'withdrawn'
        row['status'] = 'cancelled'
    c['decided_by'] = ctx.run_id
    c['claim'] = {}


def boundary(ctx, operation=None):
    """An old checkpoint does not revive a replaced or cancelled decision."""
    wid = getattr(ctx, 'work_id', '')
    if not wid or getattr(ctx, 'work_alarm_id', '') or not wid.startswith('case-'):
        return
    row = store.card(wid, include_body=False)
    _check(enabled() and _valid(row, wid), 'continuity case unavailable')
    c = row['continuity']
    if c['claim'].get('run_id') == ctx.run_id and row['status'] == 'running':
        return
    _check(c.get('decided_by') == ctx.run_id, 'stale continuity return')
    if operation:
        name, args, call = operation
        _check(name in ('task_control', 'end_turn') or
               (name == 'work' and (args.get('action') == 'show' or
                (args.get('work_id') == wid and _digest([ctx.run_id, call]) in c['decisions']))),
               'case decision recorded; close this turn')


def accepted_in(rid):
    return enabled() and any(row['continuity']['source']['run_id'] == rid for row in rows())


def case_id(ctx, slot=''):
    address = [ctx.origin_chat_id, ctx.origin_message_ids] if ctx.origin_message_ids else [ctx.run_id]
    return 'case-' + _digest([address, slot])[:32]


def execute(ctx, action, *, _call_id='', **kwargs) -> dict:
    """Exact replay returns the current card, never another decision or report."""
    _check(enabled() and isinstance(ctx, RunContext), 'continuity disabled or no bound run')
    args = {k: v for k, v in kwargs.items() if v is not None}
    _check(isinstance(action, str) and action in _FIELDS and args.keys() <= _FIELDS[action],
           'unknown work action or unexpected fields')
    for k, value in args.items():
        if k == 'workers':
            _worker_group(value)
        elif k not in ('revision', 'reply_to', 'personal', 'report_required'):
            _check(isinstance(value, str) and (value.strip() or k in ('reason', 'slot'))
                   and '\x00' not in value and not credential_floor(value), 'invalid work text: ' + k)
    if action == 'accept':
        # A redelivered message can have a new run/call. Distinct intentions from
        # one trigger need explicit slots; edited arguments are not fresh assent.
        wid = case_id(ctx, args.get('slot', ''))
    else:
        wid = args.get('work_id', '')
        _check((store._dir(wid) / 'TASK.md').is_file(), 'case unavailable')
    if action == 'show':
        row = store.card(wid, include_body=False)
        _admit(ctx, row, wid)
        return row
    request = _digest([action, args])
    key = _digest([ctx.run_id, _call_id or request])
    directory = store._dir(wid)
    # Validate a new acceptance before _Lock creates a directory. Always re-read
    # under that lock: another thread may have accepted the same trigger first.
    initial = None
    if action == 'accept' and not (directory / 'TASK.md').is_file():
        initial = _new(ctx, wid, args, _call_id)
    with store._Lock(directory):
        row = store.card(wid)
        if initial is not None and row is None:
            row = initial
            body, before = store._body_header(row), ''
            row['continuity']['accept_sha256'] = request
        else:
            _admit(ctx, row, wid)
            body, before = row.pop('body'), row['status']
            c = row['continuity']
            if action == 'accept':
                _check(c['accept_sha256'] == request, 'slot already taken; revise or use another slot')
                # A crash can leave a visible replacement before its directory sync.
                sync_directory(directory)
                return row
            if key in c['decisions']:
                _check(c['decisions'][key] == request, 'call changed on replay')
                return row
            _decide(ctx, row, action, args)
        row['continuity']['decisions'][key] = request
        return _save(row, body, before, action, run_id=ctx.run_id, call_id=_call_id,
                     reason=args.get('reason', ''), request_sha256=request,
                     goal=row['goal'], next_move=row['continuity']['next_move'])
