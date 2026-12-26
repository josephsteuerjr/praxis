"""Read-only, conversation-scoped projections of local commitments.

The public schedule is still a separate, no-argument call. Neither reading a
case nor inspecting a run here acquires a claim, dispatches or repairs it.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path

from core.secrets import credential_floor
import frame_language
from run_context import RunContext
import tool_report
import work_cases
import work_origin
import work_overview as ov
import work_store

INVALID = (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError,
           OverflowError, RecursionError, StopIteration, work_store.WorkConflict)
_ORDER = ('reconciliation', 'decision', 'continue', 'waiting', 'paused', 'closed')


def _encode(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    # Keep authored labels inside the same physical JSON line in the frame.
    for char in '\x85\u2028\u2029<>':
        encoded = encoded.replace(char, '\\u%04x' % ord(char))
    return encoded.encode('utf-8', 'backslashreplace').decode()


def _excerpt(value):
    # Screen the whole value *before* clipping, including a token across the cut.
    if not isinstance(value, str) or credential_floor(value):
        return None
    value = ' '.join(value.split())
    size = min(len(value), 200)
    while len(_encode(value[:size])) > 270:
        size = size * 3 // 4
    return value[:size] + ('…' if size < len(value) else '')


def _case(row, now):
    c = row['continuity']
    mode, event, when = c['wait_for'], c['event'], c['when']
    state = row['status']
    required = c['report_required']
    report = c['report'].get('state') or ('owed' if required and state != 'cancelled' else 'none')
    if (mode not in work_cases._MODES
            or type(required) is not bool or not isinstance(event, dict)
            or type(when) not in (int, float) or not math.isfinite(when)
            or report not in ('owed', 'none', 'ready', 'unknown', 'accepted', 'withdrawn')
            or (report != 'none' and not required) or (event and mode not in ('forge', 'all') and not work_cases._matches(c, event))
            or (state == 'verifying') != (report in ('ready', 'unknown'))
            or ('time_rule' in c and (mode not in ('document', 'message')
                                      or c['time_rule'] not in ('both', 'either')))):
        raise ValueError('inconsistent_case')
    if state in work_store.TERMINAL:
        group = 'closed'
    elif report == 'unknown' or state == 'blocked':
        group = 'reconciliation'
    elif state in ('verifying', 'running') or c['claim']:
        group = 'waiting'
    elif mode in ('message', 'document'):
        group = 'decision' if work_cases.input_due(c, bool(event), now.timestamp()) else 'waiting'
    elif mode == 'time':
        group = 'decision' if when <= now.timestamp() else 'waiting'
    elif mode in ('forge', 'all'):
        group = 'waiting'
    elif mode == 'ready':
        group = 'continue'
    else:
        group = 'paused'
    item = dict(kind='case', key='case:' + row['id'], id=row['id'], revision=row['revision'],
                state=state, group=group, wait_for=mode, report_required=required,
                report_state=report, input_received=bool(event), source_chat=c['source']['chat_id'],
                goal=_excerpt(row['goal']), next_move=_excerpt(c['next_move']))
    if mode in ('forge', 'all'):
        workers = work_cases.forge_workers(c)
        receipts = event.get('receipts', [event] if event else [])
        if receipts and (len(receipts) != len(workers) or any(
                r.get('task_id') != w['forge_task'] or r.get('agent_id') != w['forge_agent']
                or r.get('status') not in ov.TERMINAL['agents'] or not ov._matches(ov.HASH, r.get('result_sha256'))
                for w, r in zip(workers, receipts))):
            raise ValueError('inconsistent_receipt')
        item.update(workers=len(workers), reserved_receipts=len(receipts))
        if state == 'waiting':
            # Observe files only. Polling a live worker here can reap a process.
            fs = ov._Files(work_store.BASE)
            observed = []
            for w in workers:
                task, uid = w['forge_task'], w['forge_agent']
                if not ov._matches(r'code-[a-f0-9]{8}', task) or not ov._matches(r'agent-[a-f0-9]{8}', uid):
                    raise ValueError('invalid_worker')
                task_path = ov.FORGE / task
                directory = task_path / 'agents' / uid
                meta = fs.load(task_path / 'task.json', 'forge', required=True) or {}
                request = fs.load(directory / 'request.json', 'forge', required=True) or {}
                if (meta.get('id') != task or meta.get('linked_work') or meta.get('self_review')
                        or meta.get('source_update') or meta.get('coordinator_task_id')
                        or ov._mapping(meta.get('run_context')).get('run_id') not in [*row['run_ids'], c['source']['run_id']]
                        or request.get('id') != uid or request.get('task_id', task) != task
                        or request.get('parent_unit_id')):
                    item.update(group='reconciliation')
                    break
                value = fs.load(directory / 'result.json', 'forge') or {}
                if (value.get('status') in ov.TERMINAL['agents'] and value.get('task_id', task) == task
                        and value.get('agent_id', uid) == uid and value.get('id', uid) == uid):
                    observed.append(value['status'])
            item['terminal_observations'] = len(observed)
            if fs.problems:
                item.update(group='reconciliation')
            elif len(observed) == len(workers):
                item.update(group='decision')
    if state == 'verifying' and c['report'].get('notice_revision') and required:
        item.update(report_kind='blocker', final_report_due=True)
    if c.get('reason'):
        item['reason'] = _excerpt(c['reason'])
    if row.get('blocker'):
        item['blocker'] = _excerpt(row['blocker'])
    if 'time_rule' in c:
        item['time_rule'] = c['time_rule']
    if mode == 'time' or 'time_rule' in c:
        item['when'] = datetime.fromtimestamp(when, ov.UTC).isoformat()
    if stamp := ov._stamp(row.get('updated_at') or row.get('created_at')):
        item['at'] = stamp.isoformat()
    if credential_floor(_encode(item)):
        raise ValueError('sensitive_metadata')
    return item


def admitted(fs, ctx, wid, *, open_only=False):
    """Use work.show's authority, not the presence of a card at a known path."""
    row = fs.load(Path('work/tasks') / wid / 'TASK.md', 'cards', 'header', required=True)
    if not row or (open_only and row.get('status') in work_store.TERMINAL):
        return None
    c = row['continuity']
    if ctx.work_id:
        if (wid != ctx.work_id or row['status'] != 'running'
                or c['claim'].get('run_id') != ctx.run_id):
            return None
    elif ctx.origin_chat_id != c['source']['chat_id']:
        return None  # Don't verify the sources of unrelated conversations.
    work_cases._admit(ctx, row, wid)
    return row


def _page(rows, selector, cursor, limit):
    digest = hashlib.sha256(_encode([selector, rows]).encode()).hexdigest()
    start = 0
    if cursor is not None:
        if not ov._matches(r'[0-9a-f]{64}:[1-9][0-9]{0,9}', cursor):
            raise ValueError('invalid_cursor')
        saved, offset = cursor.split(':')
        start = int(offset)
        if saved != digest or start >= len(rows):
            raise ValueError('stale_cursor')
    end = min(start + limit, len(rows))
    return rows[start:end], dict(total=len(rows), offset=start, remaining=len(rows) - end,
                                  next=f'{digest}:{end}' if end < len(rows) else None)


def _options(fs, cards):
    desires = {}
    for event in fs.load('desires/events.jsonl', 'desires', 'events') or []:
        did = event.get('desire_id')
        state = ov._mapping(event.get('state'))
        if (event.get('schema') != 'praxis.desire.event.v1' or
                not ov._matches(r'desire-[A-Za-z0-9][A-Za-z0-9._:-]{0,91}', did) or
                state.get('status') not in ('active', 'latent', 'blocked', 'satisfied', 'released')):
            fs.warn('desires')
            continue
        desires[did] = state
    attached = set()
    for item in cards.values():
        did = item.get('desire_id')
        if did in desires and item['group'] != 'closed':
            attached.add(did)
            item['desire_state'] = desires[did]['status']
            item['next_move'] = _excerpt(desires[did].get('next_move') or '')
    for did, state in desires.items():
        if did not in attached and state['status'] in ('active', 'blocked'):
            yield dict(kind='desire', id=did, state=state['status'], group='option',
                       goal=_excerpt(state.get('statement')), next_move=_excerpt(state.get('next_move') or ''),
                       at=_excerpt(state.get('last_changed') or ''))
    notes = {}
    for e in fs.load('notes/events.jsonl', 'notes', 'events') or []:
        key = e.get('note_id')
        if e.get('schema') != 'praxis.authored_note.event.v1' or not ov._matches(r'note-[A-Za-z0-9][A-Za-z0-9._:-]{0,91}', key):
            fs.warn('notes')
            continue
        if e.get('event_type') in ('written', 'closed'):
            notes.pop(key, None)
        if e.get('event_type') == 'written' and e.get('scope') == 'global' and e.get('kind') in ('note', 'question'):
            notes[key] = dict(kind='note', id=key, state=e['kind'], group='option', at=_excerpt(e.get('ts') or ''))
    yield from notes.values()


def _forge_detail(fs, ctx, tid, now):
    import agenda_forge
    import work_lifecycle
    if (ctx.work_id or not work_lifecycle.enabled() or not work_lifecycle.ROOT.fullmatch(tid)):
        raise ValueError('unavailable')
    work, row, proof, task = agenda_forge._linked(fs, tid)
    source = work_origin._read(row['source_run'])
    here = work_origin.source(ctx)
    if (proof['address']['channel'] != 'window' or row['address']['chat'] != ctx.origin_chat_id
            or any(source[k] != here[k] for k in ('scope', 'owner_stamp', 'chat_id', 'principal_id'))):
        raise ValueError('unavailable')
    fence = agenda_forge._control(fs, tid)
    group, state = agenda_forge._state(task, work, fence, set(), agenda_forge._uncertain(task, work))
    item = dict(kind='forge', key='forge:' + tid, id=tid, group=group, state=state, work=work,
                goal=_excerpt(row['goal']), task_status=task['status'])
    return dict(ok=True, scope='window', as_of=now.isoformat(), view='work', read_only=True,
                root=item, executions=[], units_deferred=True, next=None, coverage='linked_metadata_only')


def _uncertain(item):
    return item['group'] == 'reconciliation' or bool(item.get('reconciliation_required'))


def _group_page(items, result, selector, cursor, limit, group):
    # Preserve the breakdown of the authorized inventory even when selecting
    # a subset. The page total, offset and next refer only to that subset.
    result['counts'] = dict(Counter(i['group'] for i in items))
    if group is not None:
        selector.extend(('group', group))
        items = ([i for i in items if _uncertain(i)] if group == 'reconciliation'
                 else [i for i in items if i['group'] == group])
    return _page(items, selector, cursor, limit)


def _private(base, view, root, cursor, limit, now, selected_group, run_prefix):
    """Read the private inventory. Local conversations and their cases stay in their rooms."""
    import agenda_forge
    import agenda_runs
    import tasks
    if view not in ('unified', 'reconciliation', 'work') or (root is not None) != (view == 'work'):
        raise ValueError('invalid_view')
    fs = ov._Files(base, entry_budget=65536)
    fs.remaining = 128 * 1024 * 1024
    items = []
    for wid in fs.ids('work/tasks', ov.CARD, 'cards'):
        if work_store.is_case_id(wid):
            continue
        card = fs.load(Path('work/tasks') / wid / 'TASK.md', 'cards', 'header', required=True)
        if (not card or card.get('schema') != work_store.SCHEMA or card.get('id') != wid
                or card.get('kind') == 'continuity' or card.get('status') not in work_store.STATUSES):
            fs.warn('cards')
            continue
        state = card['status']
        group = ('closed' if state in work_store.TERMINAL else 'stop' if card.get('frozen_by_her') else
                 {'ready': 'continue', 'inbox': 'decision', 'blocked': 'decision'}.get(state, 'waiting'))
        items.append(dict(kind='card', id=wid, group=group, state=state, goal=_excerpt(card.get('goal')),
                          at=card.get('updated_at'), desire_id=card.get('desire_id')))
    items.extend(_options(fs, {item['id']:item for item in items}))
    for alarm in fs.load('tasks.json', 'alarms', 'list') or []:
        if alarm.get('status') not in ('pending', 'focus_pending'):
            continue
        aid = alarm.get('id')
        if not ov._matches(ov.ALARM, aid) or alarm.get('kind') not in tasks.KINDS:
            fs.warn('alarms')
            continue
        due = tasks._deadline(alarm, now)
        group = ('reconciliation' if not tasks._is_open(alarm) or alarm.get('when') and not due
                 else 'waiting' if alarm.get('claim') or alarm.get('after_run') or alarm.get('after_forge')
                 or due and due > now else 'decision')
        items.append(dict(kind='alarm', id=aid, group=group, state=alarm['kind'],
                          when=due.isoformat() if due else None, claimed=bool(alarm.get('claim'))))
    controls = [p for p in ('.panic', '.control/autonomy-paused.json') if fs.present(p)]
    if controls:
        items.append(dict(kind='control', id='hold', state='hold', group='stop'))
    facts, signals = {}, []
    ov._signals(fs, now, signals, facts, inventory=True)
    ov._maintenance(fs, now, signals, facts)
    for signal in signals:
        group = ('maintenance' if signal['kind'] == 'maintenance' else
                 {'waiting':'waiting','uncertain':'reconciliation'}.get(signal['state'], 'decision'))
        items.append(dict(kind=signal['kind'], id=signal['id'], state=signal['state'], group=group))
    if any(facts['mail'][k] for k in ('new', 'drafted', 'approved')):
        items.append(dict(kind='mail', id='inbox', group='decision', state='inventory'))
    items.extend(agenda_forge.collect(fs, now, detail=root, selected=set()))
    items.extend(agenda_runs.private_census(fs, prefix=run_prefix or ''))
    for item in items:
        item['key'] = item['kind'] + ':' + item['id']
    result = dict(ok=True, scope='private', as_of=now.isoformat(), view=view, read_only=True,
                  controls=controls, facts=facts, issues=dict(fs.problems), partial=bool(fs.problems),
                  coverage='private_metadata_no_window_cases')
    selector = ['private', view, root, controls, result['issues']]
    if run_prefix is not None:
        selector.extend(('run_prefix', run_prefix))
        result['run_prefix'] = run_prefix
    if root is not None:
        item, = [entry for entry in items if root in (entry['key'], entry['id'])]
        executions = item.pop('executions', [])
        page, info = _page(executions, [selector, item], cursor, limit)
        return dict(result, root=item, executions=page, **info)
    visible = []
    for item in items:
        if not _uncertain(item) and (item['group'] == 'closed' or view == 'reconciliation'):
            continue
        if 'executions' in item:
            executions = item.pop('executions')
            item['execution_count'] = None if item.get('units_deferred') else len(executions)
        visible.append(item)
    visible.sort(key=lambda i: (i['group'], str(i.get('at') or ''), i['key']))
    page, info = _group_page(visible, result, selector, cursor, limit, selected_group)
    return dict(result, items=page, **info)


def _read(base, ctx, *, view, root=None, cursor=None, limit=None, group=None, run_prefix=None):
    if not isinstance(ctx, RunContext) or not work_cases.enabled():
        raise ValueError('unavailable')
    limit = 12 if limit is None else limit
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('invalid_limit')
    if view in ('day', 'shelf'):
        import work_desk
        if not work_desk.private(ctx) or Path(base) != Path(work_store.BASE):
            raise ValueError('unavailable')
        if any(field is not None for field in (root, group, run_prefix)):
            raise ValueError('invalid_view')
        return work_desk.page(ctx, view, cursor=cursor, limit=limit)
    import work_hand
    private = work_hand.private_agenda(ctx)
    if group is not None and (view != 'unified' or group not in work_hand.AGENDA_GROUPS):
        raise ValueError('invalid_group')
    if run_prefix is not None and (not private or view != 'reconciliation'
                                   or not ov._matches(r'[A-Za-z0-9_.-]{1,255}', run_prefix)):
        raise ValueError('invalid_run_prefix')
    if private:
        return _private(base, view, root, cursor, limit, datetime.now(ov.UTC), group, run_prefix)
    if not work_cases.available(ctx):
        raise ValueError('unavailable')
    if view == 'work' and isinstance(root, str) and root.removeprefix('forge:').startswith('code-'):
        if cursor is not None:
            raise ValueError('invalid_cursor')
        return _forge_detail(ov._Files(base), ctx, root.removeprefix('forge:'), datetime.now(ov.UTC))
    if view not in ('work', 'runs', 'unified', 'reconciliation') or (view in ('unified','reconciliation') and root is not None):
        raise ValueError('invalid_view')
    exact = root.removeprefix('case:') if isinstance(root, str) else None
    if root is not None and not work_store.is_case_id(exact):
        raise ValueError('unavailable')
    if ctx.work_id and (not work_store.is_case_id(ctx.work_id) or (exact and ctx.work_id != exact)):
        raise ValueError('unavailable')
    now = datetime.now(ov.UTC)
    fs = ov._Files(base)
    fs.remaining = 64 * 1024 * 1024
    selected = ctx.work_id or exact
    ids = [selected] if selected else filter(work_store.is_case_id, fs.ids('work/tasks', ov.CARD, 'inventory'))
    if fs.problems:
        raise ValueError('unavailable')
    cards, links, stamps = {}, {}, set()
    for wid in ids:
        try:
            row = admitted(fs, ctx, wid, open_only=view != 'runs' and not exact)
            if row is None:
                continue
            source = row['continuity']['source']
            runs = row['run_ids']
            if not isinstance(runs, list) or not all(isinstance(r, str) for r in runs):
                continue
            stamps.add(source['owner_stamp'])
            cards[wid] = _case(row, now)
            links[wid] = (source, runs)
        except INVALID:
            continue  # Neither titles nor error counts for a different audience.
    if len(stamps) > 1 or (selected and not cards) or fs.problems.get('cards.overflow'):
        raise ValueError('unavailable')
    scope = 'focused' if ctx.work_id else 'window'
    selector = [scope, ctx.origin_chat_id, ctx.work_id, sorted(stamps), view, exact]
    result = dict(ok=True, scope=scope, view=view, read_only=True, as_of=now.isoformat(),
                  coverage='readable_matching_cases')
    if view in ('runs', 'reconciliation') or exact:
        import agenda_runs
        runs = ov._Files(base)
        runs.remaining = 96 * 1024 * 1024
        related = agenda_runs.collect(runs, links)
        result['partial'] = bool(runs.problems)
        selector.extend((result['partial'], sorted((key, c['revision']) for key, c in cards.items())))
        if runs.problems:
            result['issues'] = sorted(runs.problems)
            selector.append(result['issues'])
    if view == 'runs' or exact:
        result['note'] = frame_language.text('work.agenda.doubt')
        page, info = _page(related, selector, cursor, limit)
    else:
        items = sorted(cards.values(), key=lambda i: (_ORDER.index(i['group']), i.get('at', ''), i['id']))
        if view == 'reconciliation':
            items = [item for item in items if _uncertain(item)] + related
        page, info = _group_page(items, result, selector, cursor, limit, group)
    if not work_cases.available(ctx):
        raise ValueError('unavailable')
    if exact and view == 'work':
        return dict(result, root=cards[exact], executions=page, **info)
    return dict(result, items=page, **info)


@frame_language.pinned
@work_origin.read_scope()
def read(base, ctx, **kwargs):
    try:
        result = _read(base, ctx, **kwargs)
        value = _encode(result)
        if credential_floor(value):
            raise ValueError('sensitive_metadata')
        tool_report.note(outcome='partial' if result.get('partial') else 'ok')
        return value
    except INVALID as exc:
        # Do not relay paths, keys, arguments, drafts or exception bodies.
        code = str(exc) if isinstance(exc, ValueError) else ''
        if code not in ('invalid_limit', 'invalid_view', 'invalid_cursor', 'stale_cursor',
                        'invalid_group', 'invalid_run_prefix'):
            code = 'unavailable'
        tool_report.note(outcome='refused')
        return _encode(dict(ok=False, error=code))
