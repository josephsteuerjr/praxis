"""Ordinary commitments accepted in one local owner conversation.

TASK.md owns the decision, its replay key, the wait and any outstanding report.
The source run is provenance, not a worker. Only a reserved private return can
attach to a case. This layer neither schedules a turn nor sends a message.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import logging
import os

from core.file_state import sync_directory
from core.secrets import credential_floor
from run_context import RunContext
import run_manager
import work_origin
import work_store as store
from work_store import is_case_id

log = logging.getLogger(__name__)
PROTOCOL = 1
LINKED_WINDOW_PROTOCOL = 1

# A return has no interlocutor. Its only delivery address is the verified
# source of the case. This is a routing rule for the product's own hands,
# not a sandbox for user-authored code or an OS permission boundary.
DIRECT_OUTPUT = frozenset({'reply', 'send_message', 'send_file', 'narrate', 'speak',
                           'react', 'send_email', 'telegram_account', 'generate_image'})

_WORKERS = {'workers', 'forge_task', 'forge_agent'}
_WAIT = {'wait_for', 'when', 'time_rule'} | _WORKERS
_MOVE = _WAIT | {'next_move', 'reason'}
_EDIT = {'work_id', 'revision', 'reason'}
_FIELDS = {
    'accept': _MOVE | {'goal', 'slot', 'report_required'},
    'revise': _EDIT | _MOVE | {'goal'}, 'defer': _EDIT | _MOVE | {'report_text'},
    'finish': _EDIT | {'evidence', 'report_text'}, 'cancel': _EDIT,
    'show': {'work_id'},
}
_MODES = ('ready', 'manual', 'time', 'message', 'document', 'forge', 'all')


def enabled() -> bool:
    return os.getenv('PRAXIS_CONTINUITY') == '1'


def _check(ok, code='unavailable'):
    if not ok:
        raise ValueError(code)


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _address(src, slot):
    # A replay of the same owner input may have a different run and call.
    return 'case-' + _digest([src['owner_stamp'], src['chat_id'], src['ingress_id'], slot])[:32]


def _valid(row, wid) -> bool:
    if not (is_case_id(wid) and isinstance(row, dict) and row.get('id') == wid
            and row.get('schema') == store.SCHEMA and row.get('kind') == 'continuity'
            and row.get('status') in store.STATUSES and type(row.get('revision')) is int
            and row['revision'] > 0 and isinstance(row.get('run_ids'), list)
            and isinstance(row.get('continuity'), dict)):
        return False
    c = row['continuity']
    src = c.get('source')
    return (isinstance(src, dict) and all(isinstance(src.get(k), str) and src[k]
            for k in ('owner_stamp', 'chat_id', 'ingress_id', 'run_id'))
            and isinstance(c.get('slot'), str) and _address(src, c['slot']) == wid
            and c.get('wait_for') in _MODES and isinstance(c.get('cursor'), str)
            and type(c.get('report_required')) is bool
            and all(isinstance(c.get(k), dict) for k in ('event', 'claim', 'report', 'decisions')))


@work_origin.read_scope()
def rows(*, statuses=None, room=None, source_run=None) -> list[dict]:
    if not enabled():
        return []
    result = []
    for wid in store.task_ids(include_cases=True):
        if not is_case_id(wid):
            continue
        try:
            row = store.card(wid, include_body=False)
        except OSError:
            log.warning('Unreadable case [%s]', wid, exc_info=True)
            continue
        if (_valid(row, wid) and row['status'] not in store.TERMINAL
                and (statuses is None or row['status'] in statuses)
                and (room is None or row['continuity']['source']['chat_id'] == room)
                and (source_run is None or row['continuity']['source']['run_id'] == source_run)
                and work_origin.verify(row['continuity']['source'])):
            result.append(row)
    return sorted(result, key=lambda r: str(r.get('created_at') or ''))


def accepted_in(rid):
    return bool(rows(source_run=rid))


def _source(ctx):
    _check(isinstance(ctx, RunContext) and not ctx.work_id and not ctx.work_alarm_id)
    return work_origin.source(ctx)


def case_id(ctx, slot=''):
    return _address(_source(ctx), slot)


def _admit(ctx, row, wid):
    """Read and edit in the exact owner room, or in this one reserved return."""
    _check(enabled() and isinstance(ctx, RunContext) and _valid(row, wid))
    c = row['continuity']
    src = c['source']
    _check(work_origin.verify(src))
    if not ctx.work_id:
        current = _source(ctx)
        _check(all(current[k] == src[k] for k in ('chat_id', 'owner_stamp', 'scope', 'principal_id')))
        return
    _check(ctx.work_id == wid and not ctx.work_alarm_id and ctx.kind == 'task_window'
           and ctx.scope == 'owner' and ctx.principal_id == 'praxis:self'
           and ctx.origin_chat_id is None and ctx.delivery_chat_id is None
           and row['run_ids'] and row['run_ids'][-1] == ctx.run_id)
    _check((c['claim'].get('run_id') == ctx.run_id and row['status'] == 'running'
            and c['claim'].get('revision') == row['revision'] - 1)
           or (not c['claim'] and c.get('decided_by') == ctx.run_id), 'stale')


def available(ctx) -> bool:
    if not enabled() or not isinstance(ctx, RunContext):
        return False
    try:
        if not ctx.work_id:
            _source(ctx)  # Reads and verifies the immutable evidence of this very run.
        else:
            _check(is_case_id(ctx.work_id))
            _admit(ctx, store.card(ctx.work_id, include_body=False), ctx.work_id)
        return True
    except (ValueError, OSError, run_manager.RunError):
        return False


def _save(row, body, before, action, **decision):
    wid, c = row['id'], row['continuity']
    row.update(revision=row['revision'] + 1, updated_at=store._now())
    if row['status'] in store.TERMINAL:
        row['closed_at'] = row['updated_at']
    payload = store._dump(row, body).encode()
    _check(enabled(), 'disabled')
    store._append(wid, 'intent', action=action, revision=row['revision'], from_status=before,
                  to_status=row['status'], wait_for=c['wait_for'], when=c['when'],
                  ingress_id=c['event'].get('ingress_id'), claim_run=c['claim'].get('run_id'),
                  report_state=c['report'].get('state'), **decision)
    run_manager._atomic_bytes(store._dir(wid) / 'TASK.md', payload)
    sync_directory(store._dir(wid))
    store._append(wid, 'committed', revision=row['revision'])
    return row


def update(work_id, fn) -> dict:
    """Dispatcher/delivery exercise their own exact conditions under the same lock."""
    _check(enabled() and is_case_id(work_id))
    directory = store._dir(work_id)
    _check((directory / 'TASK.md').is_file())
    with store._Lock(directory):
        row = store.card(work_id)
        _check(_valid(row, work_id) and row['status'] not in store.TERMINAL)
        source = row['continuity']['source']
        _check(work_origin.verify(source))
        original = _digest(source)
        body, before = row.pop('body'), row['status']
        fn(row)
        _check(_valid(row, work_id) and _digest(row['continuity']['source']) == original)
        return _save(row, body, before, 'update')


def attach_run(wid, rid):
    def attach(row):
        claim = row['continuity']['claim']
        _check(rid and row['status'] == 'running' and claim.get('run_id') == rid
               and claim.get('revision') == row['revision'] and rid not in row['run_ids'], 'stale')
        row['run_ids'].append(rid)
    return update(wid, attach)


def _worker_group(workers):
    _check(isinstance(workers, list) and len(workers) >= 2, 'invalid_workers')
    seen = set()
    for member in workers:
        _check(isinstance(member, dict) and member.keys() == {'forge_task', 'forge_agent'}
               and all(isinstance(v, str) and v.strip() and '\x00' not in v and not credential_floor(v)
                       for v in member.values()), 'invalid_workers')
        pair = member['forge_task'], member['forge_agent']
        _check(pair not in seen, 'duplicate_worker')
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
    import work_exit
    c = row['continuity']
    mode = args.get('wait_for', 'ready')
    _check(mode in _MODES, 'wait_for')
    if work_exit.enabled():
        if mode == 'manual':
            _check(c['reason'].strip(), 'pause_reason')
        if mode == 'ready' and c.get('claim'):
            _check(args.get('next_move'), 'ready_step')
    c.pop('time_rule', None)
    c.pop('timed_return', None)
    for key in (*_WORKERS, 'lost_worker', 'forge_conflict'):
        c.pop(key, None)
    c.update(wait_for=mode, when=0)
    selected = args.keys() & _WORKERS
    required = {'all': {'workers'}, 'forge': {'forge_task', 'forge_agent'}}.get(mode, set())
    _check(selected == required, 'wait_for')
    if required:
        c.update({key: args[key] for key in selected})
        import forge
        import tasks
        taken = {tuple(pair) for pair in c.get('consumed_forge', [])} | tasks.selected_forge_pairs()
        try:
            _check(all((m['forge_task'], m['forge_agent']) not in taken for m in forge_workers(c))
                   and forge_receipt(row) is not None, 'invalid_workers')
        except forge.FocusChildConflict:
            raise ValueError('forge_conflict') from None
    if 'time_rule' in args:
        _check(mode in ('message', 'document') and args['time_rule'] in ('either', 'both'), 'time_rule')
        c['time_rule'] = args['time_rule']
    if mode == 'time' or 'time_rule' in c:
        try:
            when = datetime.fromisoformat(args.get('when', '').replace('Z', '+00:00'))
            _check(when.tzinfo is not None, 'when')
            c['when'] = when.timestamp()
        except (ValueError, OverflowError, OSError):
            raise ValueError('when') from None
    else:
        _check('when' not in args, 'time_rule' if mode in ('message', 'document') else 'wait_for')
    row.update(status='ready' if mode == 'ready' else 'waiting', blocker='', phase='execute')


def _matches(c, event) -> bool:
    return bool(c['wait_for'] in ('message', 'document') and event
                and event['chat_id'] == c['source']['chat_id']
                and event['ingress_id'] > c['cursor'] >= c['source']['ingress_id']
                and (c['wait_for'] == 'message' or event['documents']))


def input_due(c, received, now):
    """A clean retry preserves the input/time cut of the original reservation."""
    _check(not c['event'] or received, 'stale')
    fixed = c.get('timed_return')
    if fixed is not None:
        _check(isinstance(fixed, dict) and 'time_rule' in c and type(fixed.get('as_of')) in (int, float)
               and fixed.get('received') is bool(received)
               and fixed.get('elapsed') is (c['when'] <= fixed['as_of']), 'stale')
        now = fixed['as_of']
    if 'time_rule' not in c:
        return bool(received)
    _check(c['time_rule'] in ('either', 'both'), 'time_rule')
    elapsed = c['when'] <= now
    due = (received or elapsed) if c['time_rule'] == 'either' else (received and elapsed)
    _check(fixed is None or due, 'stale')
    return bool(due)


def _new(source, wid, args, call):
    _check('goal' in args and 'next_move' in args, 'goal')
    _check(type(args.get('report_required')) is bool, 'report_required')
    c = dict(source=dict(source, call_id=call), slot=args.get('slot', ''),
             report_required=args['report_required'], reporting_choice=args['report_required'],
             next_move=args['next_move'], reason=args.get('reason', ''), cursor=source['ingress_id'],
             event={}, claim={}, report={}, decisions={})
    row = dict(schema=store.SCHEMA, kind='continuity', id=wid, revision=0,
               goal=args['goal'], origin='work.accept', created_at=store._now(), continuity=c,
               run_ids=[], dod=[], evidence=[], wake={}, desire_id='', attempts=0,
               last_attempt='', frozen_by_her=False)
    _arm(row, args)
    return row


def _decide(ctx, row, action, args):
    c = row['continuity']
    withdrawing = action == 'cancel' and c['report'].get('state') == 'ready'
    _check(row['status'] not in store.TERMINAL and
           (withdrawing or (not c['report'] and row['status'] != 'verifying')), 'closed')
    _check(type(args.get('revision')) is int and args['revision'] == row['revision'], 'revision')
    ingress = ''
    if ctx.work_id:
        _check(c['claim'].get('run_id') == ctx.run_id, 'decided')
    else:
        # A lost inbox ACK can start a different run for the same note. It
        # can read the case and replay accept, not issue a new instruction
        # under a fresh run ID (in particular after the owner's Stop).
        ingress = _source(ctx)['ingress_id']
        previous = c.get('last_instruction', c['source'])
        _check(ingress > max(c['cursor'], previous['ingress_id']) or
               (ingress == previous['ingress_id'] and ctx.run_id == previous['run_id']), 'stale')
        c['last_instruction'] = dict(ingress_id=ingress, run_id=ctx.run_id)
    import work_exit
    if work_exit.enabled() and action == 'cancel':
        _check(args.get('reason', '').strip(), 'cancel_reason')
        _check(withdrawing or not c['report_required'], 'report_owed')
        if withdrawing and 'notice_revision' in c['report']:
            from work_delivery import withdraw_notice
            withdraw_notice(row, ctx.run_id, args['reason'])
            return
    prior = c['claim'].get('run_id')
    c['reason'] = args.get('reason', '')
    if action in ('revise', 'defer'):
        row['goal'] = args.get('goal', row['goal'])
        c['next_move'] = args.get('next_move', c['next_move'])
        if c['wait_for'] in ('forge', 'all') and c['event']:
            _check('wait_for' in args, 'wait_for')
            c.setdefault('consumed_forge', []).extend([m['forge_task'], m['forge_agent']] for m in forge_workers(c))
        if 'wait_for' in args:
            c['cursor'] = max(c['cursor'], c['event'].get('ingress_id', ''), ingress)
            # Consume the wake, not the document. A pause in the very chat
            # that brought the attachment can precede its first private read.
            if args['wait_for'] == 'document':
                c.pop('material', None)  # explicitly waiting for a replacement
            elif c['event'].get('documents'):
                c['material'] = c['event']
            c.update(event={}, last_run={})
            if not ctx.work_id:
                c['armed_by'] = ctx.run_id
            _arm(row, args)
        else:
            # A rename is not a resume. Preserve the prior status, event and wait.
            _check(action == 'revise' and ('goal' in args or 'next_move' in args)
                   and not args.keys() & _WAIT and not (prior or c.get('timed_return')
                   or c.get('last_run')), 'wait_for')
        if prior and prior != ctx.run_id and prior in row['run_ids']:
            # An attached, possibly paused return needs review before another can run.
            row.update(status='blocked', blocker='superseded_return')
            c['last_run'] = dict(run_id=prior, status='superseded')
        if 'report_text' in args:
            from work_delivery import validate_text
            _check(c['report_required'] and c['reason'].strip() and row['status'] != 'blocked', 'notice')
            validate_text(args['report_text'])
            c['report'] = dict(state='ready', text=args['report_text'], notice_revision=row['revision'] + 1)
            row.update(status='verifying', phase='deliver')
    elif action == 'finish':
        _check('evidence' in args, 'evidence')
        _check(('report_text' in args) == c['report_required'], 'report_text')
        row['evidence'].append(args['evidence'])
        if c['report_required']:
            from work_delivery import validate_text
            validate_text(args['report_text'])
            c['report'] = dict(state='ready', text=args['report_text'])
            row.update(status='verifying', phase='deliver')
        else:
            row['status'] = 'done'
    else:
        if withdrawing:
            c['report']['state'] = 'withdrawn'
        row['status'] = 'cancelled'
    if action != 'revise' or 'wait_for' in args:
        c['decided_by'] = ctx.run_id
        c.pop('edited_by', None)
    else:
        c['edited_by'] = ctx.run_id
    c['claim'] = {}


def _key(rid, call, request):
    return _digest([rid, call or request])


def private_return(wid):
    import work_desk
    return is_case_id(wid) or work_desk.is_desk(wid)


def boundary(ctx, operation=None):
    """After a decision allow only closing, showing this case and exact replay."""
    wid = getattr(ctx, 'work_id', '')
    import work_desk
    if work_desk.is_desk(wid):
        _check(enabled() and work_desk.private(ctx) and work_desk.authorized(wid, ctx.run_id), 'stale')
        if operation is not None:
            import owner_telegram_tools
            name, args, _ = operation
            _check(name not in DIRECT_OUTPUT and name not in owner_telegram_tools.NAMES, 'case_private_return')
            if work_desk.decided(wid, ctx.run_id):
                _check(name in ('end_turn', 'task_control', 'work', 'my_agenda'), 'decided')
        return
    if not is_case_id(wid):
        return
    row = store.card(wid, include_body=False)
    _admit(ctx, row, wid)
    c = row['continuity']
    if operation is None:
        return
    name, args, call = operation
    import owner_telegram_tools
    _check(name not in DIRECT_OUTPUT and name not in owner_telegram_tools.NAMES, 'case_private_return')
    if c['claim'].get('run_id') == ctx.run_id:
        return
    if name in ('end_turn', 'task_control'):
        return
    _check(name == 'work' and isinstance(args, dict) and args.get('work_id') == wid, 'decided')
    if args.get('action') != 'show':
        payload = {k: v for k, v in args.items() if k != 'action' and v is not None}
        request = _digest([args.get('action'), payload])
        _check(c['decisions'].get(_key(ctx.run_id, call, request)) == request, 'decided')


def execute(ctx, action, *, _call_id='', **kwargs) -> dict:
    """Exact replay returns the current card, never another decision or report."""
    _check(enabled(), 'disabled')
    _check(isinstance(ctx, RunContext))
    args = {k: v for k, v in kwargs.items() if v is not None}
    _check(isinstance(action, str) and action in _FIELDS and args.keys() <= _FIELDS[action], 'fields')
    _check('revision' not in args or type(args['revision']) is int, 'revision')
    for k, value in dict(args, call_id=_call_id).items():
        if k == 'workers':
            _worker_group(value)
        elif k not in ('revision', 'report_required'):
            _check(isinstance(value, str) and (value.strip() or k in ('reason', 'slot', 'call_id'))
                   and '\x00' not in value and not credential_floor(value), 'text')
            try:
                value.encode('utf-8')
            except UnicodeEncodeError:
                raise ValueError('text') from None
    initial = None
    if action == 'accept':
        src = _source(ctx)
        wid = _address(src, args.get('slot', ''))
        # A replay reads its original receipt even if worker files were later retired.
        if not (store._dir(wid) / 'TASK.md').is_file():
            initial = _new(src, wid, args, _call_id)
    else:
        wid = args.get('work_id')
        _check(is_case_id(wid) and (store._dir(wid) / 'TASK.md').is_file())
    if action == 'show':
        row = store.card(wid, include_body=False)
        _admit(ctx, row, wid)
        return row
    request = _digest([action, args])
    key = _key(ctx.run_id, _call_id, request)
    with store._Lock(store._dir(wid)):
        row = store.card(wid)
        if row is None and initial is not None:
            row, body, before = initial, '', ''
            _check(work_origin.verify(row['continuity']['source']))
            row['continuity']['accept_sha256'] = request
        else:
            _admit(ctx, row, wid)
            body, before = row.pop('body'), row['status']
            c = row['continuity']
            if action == 'accept':
                _check(c['accept_sha256'] == request, 'slot')
                # The replacement can be visible after a crash before its directory sync.
                sync_directory(store._dir(wid))
                return row
            if key in c['decisions']:
                _check(c['decisions'][key] == request, 'replay')
                return row
            _decide(ctx, row, action, args)
        row['continuity']['decisions'][key] = request
        return _save(row, body, before, action, run_id=ctx.run_id, call_id=_call_id,
                     reason=args.get('reason', ''), request_sha256=request,
                     goal=row['goal'], next_move=row['continuity']['next_move'])
