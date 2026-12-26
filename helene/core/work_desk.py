"""The private self desk is neither a conversation case nor a reporting channel.

The single atomic card contains the choice, its replay receipt, all prerequisite
windows and the reservation. In particular a new deadline does not retire the
window that chose the previous one. Only the dispatcher inspects run status.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import re

from core.file_state import sync_directory
from core.secrets import credential_floor
import context_policy
from run_context import RunContext
import run_manager
import social_pulse
import work_cases
import work_store as store

_SCHEMA = 'helene.work.desk.v1'
_EDIT = {'work_id', 'revision', 'reason'}
_WAIT = {'when', 'wait_for'}
_FIELDS = {
    'leave': {'slot', 'label', 'places'} | _WAIT,
    'show': {'work_id'}, 'revise': _EDIT | _WAIT | {'label'},
    'defer': _EDIT | _WAIT, 'finish': _EDIT | {'evidence'}, 'cancel': _EDIT,
}
_PLACE = {'source', 'text', 'author', 'note_id', 'start', 'end'}
_CLOSED = {'done', 'cancelled'}


def is_desk(wid):
    return isinstance(wid, str) and re.fullmatch(r'case-desk-[0-9a-f]{32}', wid) is not None


def private(ctx):
    """Classify a verified context. A return must also own its reservation."""
    return (isinstance(ctx, RunContext) and ctx.scope == 'owner' and ctx.principal_id == 'praxis:self'
            and ctx.kind == 'task_window' and ctx.origin_chat_id is None and ctx.delivery_chat_id is None
            and not ctx.origin_message_ids and not ctx.forge_task_id and not ctx.work_alarm_id
            and isinstance(ctx.hourly_pulse_id, str)
            and ((social_pulse._PULSE_ID.fullmatch(ctx.hourly_pulse_id) is not None and not ctx.work_id)
                 or (not ctx.hourly_pulse_id and is_desk(ctx.work_id))))


def _check(ok, code='unavailable'):
    if not ok:
        raise ValueError(code)


def _address(rid, slot):
    return 'case-desk-' + work_cases._digest(['desk', rid, slot])[:32]


def _root():
    return store.BASE / 'memory' / '.desk'


def _dir(wid):
    _check(is_desk(wid))
    return _root() / wid


def _path(wid):
    return _dir(wid) / 'card.json'


def decision_runs(row):
    """Include every previous author, not just the last rename and deadline."""
    c = row['continuity']
    return tuple(dict.fromkeys([c['source']['run_id'], c['wait_by'], c['decided_by'],
                               *c['authors'], *row['run_ids']]))


def _read(wid):
    # Missing and unreadable are different: never replace a damaged receipt.
    import work_overview as ov
    path = _path(wid)
    try:
        path = ov._Files(store.BASE).safe(path.relative_to(store.BASE / 'memory'))
    except FileNotFoundError:
        return None
    try:
        row = ov._json(path.read_bytes())
        seal = row.pop('state_sha256')
        c = row['continuity']
        _check(row['schema'] == _SCHEMA and row['id'] == wid == _address(c['source']['run_id'], c['slot'])
               and seal == work_cases._digest(row) and type(row['revision']) is int and row['revision'] > 0
               and row['status'] in {'running', 'waiting', 'ready', 'blocked', *_CLOSED}
               and (row['status'] == 'running') == bool(c['claim'])
               and c['wait_for'] in ('manual', 'time', 'ready') and c['personal'] is True
               and c['report_required'] is False and all(decision_runs(row)))
        return row
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError('unavailable') from None


def card(wid):
    _check(work_cases.enabled(), 'disabled')
    row = _read(wid)
    _check(row is not None)
    return row


def _save(row, *, advance=True):
    path = _path(row['id'])
    if advance:
        row.update(revision=row['revision'] + 1, updated_at=store._now())
        if row['status'] in _CLOSED:
            row['closed_at'] = row['updated_at']
    _check(work_cases.enabled(), 'disabled')
    run_manager._atomic_json(path, dict(row, state_sha256=work_cases._digest(row)))
    sync_directory(path.parent)
    if row['revision'] == 1:
        sync_directory(_root())
        sync_directory(_root().parent)
    return row


def _inventory(issues):
    try:
        with os.scandir(_root()) as entries:
            ids = sorted(entry.name for entry in entries if is_desk(entry.name))
    except FileNotFoundError:
        return
    for wid in ids:
        try:
            yield card(wid)
        except (ValueError, OSError):
            issues['desk.unavailable'] += 1


def rows():
    """A broken sibling cannot suppress the return of an intact card."""
    if not work_cases.enabled():
        return []
    return sorted((r for r in _inventory(Counter()) if r['status'] not in _CLOSED),
                  key=lambda r: r['created_at'])


def explicit(rid):
    """An explicit decision, even cancellation, wins over an inferred reminder."""
    if not rid or not work_cases.enabled():
        return False
    issues = Counter()
    for row in _inventory(issues):
        if rid in row['continuity']['authors']:
            return True
    _check(not issues)
    return False


def _mine(row, rid):
    claim = row['continuity']['claim']
    return (row['status'] == 'running' and row['run_ids'][-1:] == [rid]
            and claim.get('run_id') == rid and claim.get('revision') == row['revision'])


def _decided(row, rid):
    # Keep the right to close a paused return even after a later hourly edit.
    return row['run_ids'][-1:] == [rid] and row['continuity'].get('return_decision') == rid


def authorized(wid, rid):
    try:
        row = card(wid)
        return _mine(row, rid) or _decided(row, rid)
    except (ValueError, OSError):
        return False


def decided(wid, rid):
    try:
        return _decided(card(wid), rid)
    except (ValueError, OSError):
        return False


def claim(wid, revision, rid, now):
    """The dispatch lock holder checked the complete prior set at this revision."""
    with store._Lock(_dir(wid)):
        row = card(wid)
        c = row['continuity']
        _check(type(revision) is int and revision == row['revision'] and isinstance(rid, str)
               and rid and rid not in decision_runs(row) and not c['claim']
               and ((row['status'] == 'ready' and c['wait_for'] == 'ready') or
                    (row['status'] == 'waiting' and c['wait_for'] == 'time' and c['when'] <= now)), 'stale')
        row['status'] = 'running'
        row['run_ids'].append(rid)
        c['claim'] = dict(run_id=rid, revision=revision + 1, opened=False)
        return _save(row)


def opened(wid, rid):
    """Latch creation before the first voice, without changing the offered revision."""
    with store._Lock(_dir(wid)):
        row = card(wid)
        _check(_mine(row, rid), 'stale')
        row['continuity']['claim']['opened'] = True
        return _save(row, advance=False)


def release(wid, rid, *, interrupted=False):
    """Keep a proven aborted pre-dispatch run; forget an uncreated reservation."""
    with store._Lock(_dir(wid)):
        row = card(wid)
        c = row['continuity']
        _check(_mine(row, rid) and c['claim'].get('opened') is False, 'stale')
        if not interrupted:
            row['run_ids'].pop()
        c['claim'] = {}
        row['status'] = 'ready' if c['wait_for'] == 'ready' else 'waiting'
        return _save(row)


def block(wid, rid, reason, *, revision=None):
    with store._Lock(_dir(wid)):
        row = card(wid)
        c = row['continuity']
        _check(isinstance(reason, str) and re.fullmatch('[a-z_0-9]{1,80}', reason))
        _check(_mine(row, rid) or (row['status'] in ('ready', 'waiting') and type(revision) is int
               and row['revision'] == revision and rid in (c['wait_by'], c['decided_by'])), 'stale')
        row.update(status='blocked', blocker=reason)
        c['claim'] = {}
        return _save(row)


def line(value):
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    for char in '\x85\u2028\u2029<>':
        text = text.replace(char, '\\u%04x' % ord(char))
    return text


def _text(value, *, blank=False):
    if not isinstance(value, str) or (not blank and not value.strip()) or '\0' in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return not credential_floor(value)


def _notes(places):
    wanted = {p['note_id'] for p in places if isinstance(p.get('note_id'), str)}
    if not wanted:
        return {}
    import authored_notes
    import work_overview as ov
    # The general notebook reader skips malformed lines. Here even a damaged
    # closing line must not resurrect a note. Bind to the exact write event,
    # not just the selected substring, and reject conflicting identities.
    events = ov._Files(store.BASE).load('notes/events.jsonl', 'notes', 'events')
    notes = {}
    for event in events or ():
        key = event.get('note_id')
        if not isinstance(key, str) or key not in wanted:
            continue
        if (key in notes or event.get('schema') != authored_notes.SCHEMA
                or event.get('event_type') != 'written' or not authored_notes._NOTE_ID_RE.fullmatch(key)
                or event.get('scope') != 'global' or event.get('audience', 'owner') != 'owner'):
            notes[key] = None
        else:
            notes[key] = event
    return notes


def _select(notes, place):
    note = notes.get(place['note_id'])
    if not note or not _text(note.get('text')):
        return None
    text = note['text']
    start, end = place['start'], place['end']
    if not (type(start) is type(end) is int and 0 <= start < end <= len(text)
            and _text(text[start:end])):
        return None
    return dict(text=text[start:end], version=work_cases._digest(note), author='praxis:self')


def _normalize(places):
    _check(isinstance(places, list) and all(isinstance(p, dict) and p.keys() <= _PLACE for p in places),
           'desk_places')
    return [{k: v for k, v in p.items() if v is not None} for p in places]


def _capture(args):
    label, places = args.get('label', ''), args.get('places', [])
    _check(label or places, 'desk_label')
    saved, shown = [], []
    notes = _notes(places)
    for p in places:
        if 'note_id' in p:
            _check(p.keys() == {'note_id', 'start', 'end'} and _text(p['note_id']), 'desk_note')
            fields = _select(notes, p)
            _check(fields, 'desk_note')
            saved.append(dict(p, version=fields['version']))
            shown.append(dict(p, **fields))
        else:
            _check({'source', 'text'} <= p.keys() <= {'source', 'text', 'author'} and
                   all(_text(v) for v in p.values()), 'desk_places')
            saved.append(dict(p, version=hashlib.sha256(p['text'].encode()).hexdigest(), supplied=True))
            shown.append(saved[-1])
    _check(len(line(shown)) <= 3000, 'desk_places')
    return dict(label=label, places=saved)


def _project(places):
    notes = _notes(places)
    for p in places:
        if 'note_id' in p:
            fields = _select(notes, p)
            if fields and fields['version'] == p['version']:
                yield dict(p, **fields)
            else:
                yield dict(p, unavailable='desk_note')
        elif credential_floor(p):
            yield dict(unavailable='desk_places')
        else:
            yield p


def _present(row, *, expand=False):
    c = row['continuity']
    desk = c['desk']
    view = dict(ok=True, id=row['id'], revision=row['revision'], status=row['status'],
                continuity=dict(desk=dict(label=desk['label'], place_count=len(desk['places'])),
                                personal=True, report_required=False, wait_for=c['wait_for'], when=c['when']),
                source_run=c['source']['run_id'])
    if row['blocker']:
        view['blocker'] = row['blocker']
    if expand:
        view['places'] = list(_project(desk['places']))
        if view['places'] and len(line(view)) > (budget := context_policy.inline_chars()):
            # Keep the excerpts together. Otherwise leave the whole object in ResultRef.
            compact = dict(view, omitted=['label', 'source_run'], continuity=dict(view['continuity'],
                           desk=dict(place_count=len(view['places']))))
            compact.pop('source_run')
            if len(line(compact)) <= budget:
                return compact
    return view


def _arm(row, args):
    _check(args.get('wait_for') in ('ready', 'time', 'manual'), 'wait_for')
    work_cases._arm(row, args)
    if args['wait_for'] == 'time':
        try:
            datetime.fromtimestamp(row['continuity']['when'], timezone.utc)
        except (ValueError, OSError, OverflowError):
            raise ValueError('when') from None


def _new(wid, rid, args, request):
    c = dict(source=dict(run_id=rid), slot=args.get('slot', ''), report_required=False, personal=True,
             wait_by=rid, decided_by=rid, authors=[rid], claim={}, decisions={}, desk=_capture(args),
             accept_sha256=request)
    row = dict(schema=_SCHEMA, id=wid, revision=0, run_ids=[], created_at=store._now(), continuity=c)
    _arm(row, dict({'wait_for': 'manual'}, **args))
    return row


def _decide(row, ctx, action, args):
    rid, c = ctx.run_id, row['continuity']
    _check(row['status'] not in _CLOSED, 'closed')
    _check(args.get('revision') == row['revision'], 'revision')
    if ctx.work_id:
        _check(_mine(row, rid), 'decided')
        c['return_decision'] = rid
    else:
        _check(not c['claim'], 'stale')
    if action in ('revise', 'defer'):
        if 'wait_for' in args:
            _arm(row, args)
            c['wait_by'] = rid
        else:
            _check(action == 'revise' and 'label' in args and 'when' not in args and not ctx.work_id, 'wait_for')
        if 'label' in args:
            c['desk']['label'] = args['label']
    elif action == 'finish':
        _check('evidence' in args, 'evidence')
        row.update(status='done', evidence=args['evidence'])
    else:
        row['status'] = 'cancelled'
    c.update(claim={}, decided_by=rid, reason=args.get('reason', ''))
    if rid not in c['authors']:
        c['authors'].append(rid)


def invoke(ctx, action, *, _call_id='', **kwargs):
    _check(work_cases.enabled(), 'disabled')
    _check(private(ctx))
    args = {k: v for k, v in kwargs.items() if v is not None}
    _check(isinstance(action, str) and action in _FIELDS and args.keys() <= _FIELDS[action], 'fields')
    _check('revision' not in args or type(args['revision']) is int, 'revision')
    for key, value in dict(args, call_id=_call_id).items():
        if key == 'places':
            args[key] = _normalize(value)
        elif key != 'revision':
            _check(_text(value, blank=key in ('slot', 'reason', 'call_id')), 'text')
    _check(len(args.get('label', '')) <= 240, 'desk_label')
    rid = ctx.run_id
    if action == 'leave':
        _check(not ctx.work_id)
        wid = _address(rid, args.get('slot', ''))
    else:
        wid = args.get('work_id')
        _check(is_desk(wid) and (not ctx.work_id or wid == ctx.work_id))
    if action == 'show':
        row = card(wid)
        _check(not ctx.work_id or _mine(row, rid) or _decided(row, rid))
        return _present(row, expand=True)
    request = work_cases._digest([action, args])
    key = work_cases._key(rid, _call_id, request)
    initial = None
    if action == 'leave' and _read(wid) is None:
        initial = _new(wid, rid, args, request)
    elif action != 'leave':
        _check(_path(wid).is_file())
    with store._Lock(_dir(wid)):
        row = _read(wid)
        if row is None:
            _check(initial is not None)
            row = initial
        else:
            c = row['continuity']
            _check(not ctx.work_id or _mine(row, rid) or _decided(row, rid))
            if action == 'leave':
                _check(c['accept_sha256'] == request, 'slot')
                return _present(row)
            if key in c['decisions']:
                _check(c['decisions'][key] == request, 'replay')
                return _present(row)
            _decide(row, ctx, action, args)
        row['continuity']['decisions'][key] = request
        return _present(_save(row))


def _item(row, now):
    c, state = row['continuity'], row['status']
    mode = c['wait_for']
    group = ('closed' if state in _CLOSED else 'reconciliation' if state == 'blocked' else
             'waiting' if state == 'running' else 'option' if mode == 'manual' else
             'continue' if mode == 'ready' else 'decision' if c['when'] <= now.timestamp() else 'waiting')
    result = dict(kind='desk', id=row['id'], key='desk:' + row['id'], revision=row['revision'], state=state,
                  group=group, label=c['desk']['label'], place_count=len(c['desk']['places']),
                  wait_for=mode, at=row['updated_at'])
    if mode == 'time':
        result['when'] = datetime.fromtimestamp(c['when'], timezone.utc).isoformat()
    if row['blocker']:
        result['blocker'] = row['blocker']
    return result


def page(ctx, view, *, root=None, cursor=None, limit=None, **filters):
    """Light read only. No run history, note projection or ordinary case census."""
    import work_agenda
    _check(work_cases.enabled() and private(ctx))
    _check(view in ('day', 'shelf') and root is None and not any(v is not None for v in filters.values()),
           'invalid_view')
    limit = 12 if limit is None else limit
    _check(type(limit) is int and 1 <= limit <= 50, 'invalid_limit')
    now = datetime.now(timezone.utc)
    issues = Counter()
    if ctx.work_id:
        row = card(ctx.work_id)
        _check(_mine(row, ctx.run_id) or _decided(row, ctx.run_id))
        cards = [row]
    else:
        cards = _inventory(issues)
    shelf = view == 'shelf'
    items = [_item(row, now) for row in cards if (row['status'] in _CLOSED) == shelf]
    items.sort(key=lambda item: datetime.fromisoformat(item['at'] if shelf else item.get('when', item['at'])),
               reverse=shelf)
    result = dict(ok=True, view=view, scope='private', read_only=True, as_of=now.isoformat(),
                  partial=bool(issues), issues=dict(issues), counts=dict(Counter(i['group'] for i in items)))
    selector = ['private', view, ctx.work_id, result['issues']]
    selected, info = work_agenda._page(items, selector, cursor, limit)
    budget = context_policy.inline_chars() - len(line(dict(result, items=[], **dict(info, next='0'*80))))
    for index, item in enumerate(selected):
        budget -= len(line(item)) + 1
        if budget < 0 and index:
            selected, info = work_agenda._page(items, selector, cursor, index)
            break
    return dict(result, items=selected, **info)
