"""On-demand projections; no materialization, recovery, claims or dispatch.

A private self turn can inspect the house. A conversation may inspect its own
work.show-visible commitments and ask by exact ID about a linked Forge card
from that Telegram DM. Neither view is a runnable queue.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path

from core.secrets import credential_floor
from run_context import RunContext
import work_cases
import work_overview as ov
import work_store

GROUPS = ('stop', 'decision', 'continue', 'waiting', 'reconciliation', 'option', 'maintenance')
PROPERTIES = {
    'view': {'type': 'string', 'enum': ['schedule', 'unified', 'work', 'reconciliation'],
             'description': 'Omit for the original schedule. Unified: all duties in a private self turn, only matching work cases in a conversation. Work: inspect one root. Reconciliation: unclear outcomes, including old ones. Read only.'},
    'root': {'type': 'string', 'description': 'For view=work only: copy the exact key (kind:id) or unambiguous ID. In the original Telegram DM, code-XXXXXXXX or forge:code-XXXXXXXX reads a linked Forge card, not execution logs.'},
    'group': {'type': 'string', 'enum': list(GROUPS), 'description': 'Optional group within unified; option includes personal interests.'},
    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'description': 'Rows per page, or executions per work detail page. Default 12.'},
    'cursor': {'type': 'string', 'description': 'Copy next from the same view and filter. If the selection changed, start again.'},
    'run_prefix': {'type': 'string', 'description': 'Private reconciliation only: narrow a partial run census by run ID prefix such as run-20261224. Does not filter other sources.'},
}


def _text(value):
    if not isinstance(value, str) or credential_floor(value):
        return '[unavailable]'
    value = ' '.join(value.split())
    return value if len(value) <= 200 else value[:199] + '…'


def _case(row, now):
    c = row['continuity']
    mode, event = c['wait_for'], c['event']
    state = row['status']
    required = c['report_required']
    report = c['report'].get('state') or ('owed' if required else 'none')
    when = c['when']
    if (mode not in ('manual', 'time', 'document', 'message', 'forge', 'ready', 'all')
            or type(required) is not bool or type(c['personal']) is not bool
            or not isinstance(event, dict) or type(when) not in (int, float)
            or report not in ('owed', 'none', 'ready', 'queued', 'unknown', 'accepted', 'withdrawn')
            or (state == 'verifying') != (report in ('ready', 'queued', 'unknown'))):
        raise ValueError('inconsistent case')
    if state in work_store.TERMINAL:
        group = 'closed'
    elif row.get('frozen_by_her'):
        group = 'stop'
    elif report == 'unknown' or state == 'blocked':
        group = 'reconciliation'
    elif state in ('verifying', 'running') or c['claim']:
        group = 'waiting'
    elif mode in ('message', 'document'):
        from work_dispatch import _matches
        group = 'decision' if work_cases.input_due(c, bool(_matches(c, event)), now.timestamp()) else 'waiting'
    elif event or (mode == 'time' and when <= now.timestamp()):
        group = 'decision'
    elif mode == 'ready':
        group = 'continue'
    elif mode == 'manual' and c['personal']:
        group = 'option'
    else:
        group = 'waiting'
    item = dict(group=group, personal=c['personal'], next_move=_text(c['next_move']),
                wait_for=mode, report_required=required, report_state=report,
                input_received=bool(event), source_run=_text(c['source']['run_id']))
    if state == 'verifying' and c['report'].get('notice_revision') and required:
        item.update(report_kind='blocker', final_report_due=True)
    if c.get('reason'):
        item['reason'] = _text(c['reason'])
    if 'time_rule' in c:
        item['time_rule'] = c['time_rule']
    if mode == 'time' or 'time_rule' in c:
        item['when'] = datetime.fromtimestamp(when, ov.UTC).isoformat()
    if c.get('reply_to'):
        item['reply_to'] = c['reply_to']
    if mode in ('forge', 'all'):
        workers = work_cases.forge_workers(c)
        receipts = event.get('receipts', [event] if event else [])
        item['workers'] = len(workers)
        item['reserved_receipts'] = len(receipts)
        item['executions'] = [dict(kind='worker', task=w['forge_task'], id=w['forge_agent']) for w in workers]
    return item


def _cards(fs, ctx, private, now, exact=None):
    items = {}
    for wid in ([exact] if exact else fs.ids('work/tasks', ov.CARD, 'cards')):
        if not private and not wid.startswith('case-'):
            continue
        row = fs.load(Path('work/tasks') / wid / 'TASK.md', 'cards', 'header', required=True)
        try:
            if not row or row.get('id') != wid or row.get('schema') != work_store.SCHEMA:
                raise ValueError('card identity')
            state = row['status']
            if (state not in work_store.STATUSES or type(row['revision']) is not int or row['revision'] < 1
                    or not isinstance(row.get('run_ids'), list) or not all(isinstance(s, str) for s in row['run_ids'])):
                raise ValueError('card state')
            if row.get('kind') == 'continuity' or wid.startswith('case-'):
                if not private:
                    try:
                        work_cases._admit(ctx, row, wid)
                    except ValueError:
                        continue
                if not work_cases._valid(row, wid):
                    raise ValueError('case identity')
                item = dict(kind='case', **_case(row, now))
            else:
                group = {'ready': 'continue', 'inbox': 'decision', 'blocked': 'decision'}.get(state, 'waiting')
                if state in work_store.TERMINAL:
                    group = 'closed'
                elif row.get('frozen_by_her'):
                    group = 'stop'
                item = dict(kind='card', group=group)
                if row.get('desire_id'):
                    item['desire_id'] = _text(row['desire_id'])
            item.update(id=wid, revision=row['revision'], state=state, goal=_text(row['goal']),
                        at=_text(row.get('updated_at') or row.get('created_at') or ''))
            if row.get('blocker'):
                item['blocker'] = _text(row['blocker'])
            if private:
                item['run_ids'] = row['run_ids']
            items[wid] = item
        except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError):
            if private:
                fs.warn('cards', 'unresolved')
                items[wid] = dict(id=wid, kind='card', state='invalid', group='reconciliation')
    return items


def _email_occurrences(fs):
    import scheduled_email
    directory = Path('.state/scheduled_email')
    for name in fs.ids(directory, r'[0-9a-f]{64}\.json', 'email'):
        data = fs.load(directory / name, 'email', required=True) or {}
        intent = ov._mapping(data.get('intent'))
        key = 'scheduled-email:' + name[:-5]
        if (data.get('schema') != scheduled_email._SCHEMA or data.get('key') != key
                or not intent.get('task_id') or data.get('state') not in ('in_flight', 'unknown', 'accepted', 'pending')
                or scheduled_email.occurrence_key(dict(id=intent['task_id'], when=intent.get('when'))) != key):
            fs.warn('email')
            continue
        if data['state'] in ('in_flight', 'unknown'):
            yield key, dict(id=name[:-5], kind='scheduled_email', group='reconciliation', state=data['state'],
                            reason='Unconfirmed SMTP occurrence; do not resend.', at=_text(data.get('updated_at')))


def _alarms(fs, now, cards, statuses):
    import scheduled_email
    import tasks
    email = dict(_email_occurrences(fs))
    jobs = fs.load('tasks.json', 'alarms', 'list') or []
    freq = Counter(a['id'] for a in jobs if ov._matches(ov.ALARM, a.get('id')))
    for a in jobs:
        if a.get('status') not in ('pending', 'focus_pending'):
            continue
        aid, wid = a.get('id'), a.get('work_id')
        if not ov._matches(ov.ALARM, aid) or freq[aid] != 1 or a.get('kind') not in tasks.KINDS:
            fs.warn('alarms')
            continue
        due = tasks._deadline(a, now)
        if a['kind'] == 'email' and scheduled_email.occurrence_key(a) in email:
            continue
        group = 'waiting'
        if not tasks._is_open(a) or (a.get('when') and not due):
            group = 'reconciliation'
        elif not (a.get('claim') or a.get('after_run') or (a.get('after_forge') and not a.get('forge_result'))):
            if (due and due <= now) or (not due and not a.get('recur')):
                group = 'decision'
        item = dict(id=aid, kind='alarm', group=group, state=a['kind'], goal=_text(a.get('goal')),
                    at=_text(a.get('created') or ''), author=_text(a.get('author') or 'unspecified'),
                    when=due.isoformat() if due else None, recurring=bool(a.get('recur')),
                    claimed=bool(a.get('claim')), after_run=bool(a.get('after_run')), after_forge=bool(a.get('after_forge')))
        if a['kind'] == 'linked_window':
            from core import events
            import work_lifecycle
            if not work_lifecycle.enabled() or not events.enabled():
                item.update(group='waiting', reason='Linked return route disabled.')
        if wid:
            owner = cards.get(wid) if isinstance(wid, str) else None
            if (owner and owner['kind'] == 'card' and owner['state'] in ov.OPEN
                    and a.get('author') == 'praxis' and not a.get('recur') and a['kind'] in ('wake', 'window')):
                prior = {statuses.get(rid, 'unknown') for rid in owner['run_ids']} - ov.CLOSED
                if prior:
                    item['prior'] = sorted(prior)
                    if group != 'reconciliation':
                        item['group'] = 'reconciliation' if prior & {'unknown', 'in_doubt'} else 'waiting'
                dep, receipt = a.get('after_forge'), a.get('forge_result')
                if dep or receipt:
                    if (not isinstance(dep, list) or len(dep) != 2 or not ov._matches(ov.TASK, dep[0])
                            or not ov._matches(r'agent-[0-9a-f]{8}', dep[1]) or a.get('after_run')
                            or (receipt and (not isinstance(receipt, dict) or
                                [receipt.get('task_id'), receipt.get('agent_id')] != dep or
                                receipt.get('status') not in ov.TERMINAL['agents'] or
                                not ov._matches(ov.HASH, receipt.get('result_sha256'))))):
                        item['group'] = 'reconciliation'
                    elif item['group'] == 'decision':
                        item.update(group='waiting', reason='Saved receipt; scheduler rechecks exact result')
                owner.setdefault('executions', []).append(item)
                owner['alarms'] = owner.get('alarms', 0) + 1
                if item['group'] == 'reconciliation':
                    owner['reconciliation_required'] = True
                continue
            item.update(group='reconciliation', reason='No matching open ordinary card')
        yield item
    yield from email.values()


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
            item['next_move'] = _text(desires[did].get('next_move') or '')
    for did, state in desires.items():
        if did not in attached and state['status'] in ('active', 'blocked'):
            yield dict(kind='desire', id=did, state=state['status'], group='option',
                       goal=_text(state.get('statement')), next_move=_text(state.get('next_move') or ''),
                       at=_text(state.get('last_changed') or ''))
    notes = {}
    for e in fs.load('notes/events.jsonl', 'notes', 'events') or []:
        key = e.get('note_id')
        if e.get('schema') != 'praxis.authored_note.event.v1' or not ov._matches(r'note-[A-Za-z0-9][A-Za-z0-9._:-]{0,91}', key):
            fs.warn('notes')
            continue
        if e.get('event_type') in ('written', 'closed'):
            notes.pop(key, None)
        if e.get('event_type') == 'written' and e.get('scope') == 'global' and e.get('kind') in ('note', 'question'):
            notes[key] = dict(kind='note', id=key, state=e['kind'], group='option', at=_text(e.get('ts') or ''))
    yield from notes.values()


def _house(fs, now, cards, prefix, detail):
    import agenda_forge
    import agenda_runs
    controls = [p for p in ('.panic', '.control/autonomy-paused.json') if fs.present(p)]
    items, signals, facts = [], [], {}
    if controls:
        items.append(dict(kind='control', id='hold', state='hold', group='stop', refs=controls))
    items.extend(_options(fs, cards))
    ov._signals(fs, now, signals, facts, inventory=True)
    ov._maintenance(fs, now, signals, facts)
    if any(facts['mail'][key] for key in ('new', 'drafted', 'approved')):
        items.append(dict(kind='mail', id='inbox', group='decision', state='inventory', refs=['mailbox.json']))
    for signal in signals:
        signal['group'] = ('maintenance' if signal['kind'] == 'maintenance' else
                           {'waiting': 'waiting', 'uncertain': 'reconciliation'}.get(signal['state'], 'decision'))
        items.append(signal)
    selected = {u['task'] for item in cards.values() if item.get('workers') for u in item['executions']}
    forge = agenda_forge.collect(fs, now, detail=detail, selected=selected)
    items.extend(forge)
    observed = {(u['task'], u['id']): u['state'] for f in forge for u in f['executions'] if u['kind'] == 'worker'}
    for item in cards.values():
        if not item.get('workers'):
            continue
        for unit in item['executions']:
            unit['observed'] = observed.get((unit['task'], unit['id']), 'unverified')
        item['terminal_observations'] = sum(u['observed'] in ov.TERMINAL['agents'] for u in item['executions'])
        if item['state'] == 'waiting' and item['group'] == 'waiting':
            if item['terminal_observations'] == item['workers']:
                item.update(group='decision', observation='All terminal; dispatcher must verify exact receipts.')
            elif item['reserved_receipts']:
                item.update(group='reconciliation', observation='Reserved set no longer fully observed.')
    owners = {item['id']: item for item in forge if item['id'] not in cards}
    owners.update(cards)
    statuses = {}
    # A qualified non-run key cannot match a standalone run. Still inspect
    # linked executions and prerequisites, including duplicate ownership.
    if isinstance(detail, str) and ':' in detail and not detail.startswith('run:'):
        prefix = None
    items.extend(agenda_runs.collect(fs, now, owners, prefix=prefix, statuses=statuses))
    items.extend(_alarms(fs, now, cards, statuses))
    for item in [*cards.values(), *forge]:
        if item['kind'] in ('case', 'card', 'forge') and item['group'] in ('decision', 'continue'):
            prior = list(item.get('run_ids', []))
            if item.get('source_run'):
                prior.append(item['source_run'])
            held = {statuses.get(rid, 'unknown') for rid in prior} - ov.CLOSED
            if held:
                item.update(prior=sorted(held), group='reconciliation' if held & {'in_doubt','unknown'} else 'waiting')
                if item['kind'] == 'forge' and item.get('source_run'):
                    item.update(reconciliation_required=True, reason='Check source run and reservations before return; do not restart.')
        item.pop('run_ids', None)
        item.pop('_claim_goal', None)
    return items, controls, facts


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _page(rows, selector, cursor, limit):
    digest = hashlib.sha256(_encode([selector, rows]).encode()).hexdigest()
    start = 0
    if cursor is not None:
        if not ov._matches(r'[0-9a-f]{64}:[1-9][0-9]{0,9}', cursor):
            raise ValueError('invalid cursor')
        saved, offset = cursor.split(':')
        start = int(offset)
        if saved != digest or start >= len(rows):
            raise ValueError('changed selection; restart without cursor')
    end = min(start + limit, len(rows))
    return rows[start:end], dict(total=len(rows), offset=start, remaining=len(rows) - end,
                                  next=f'{digest}:{end}' if end < len(rows) else None)


def _dm_forge(fs, ctx, tid, now, cursor):
    import agenda_forge
    linked = agenda_forge.linked_summary(fs, tid, dm=ctx)
    if not linked or cursor is not None:
        raise ValueError('unavailable linked card')
    item, row, proof = linked
    item.update(key='forge:' + tid, reply_to=proof['address']['reply_to'])
    # A later private choice may contain personal notes. Do not repeat them
    # into a contact's DM, nor return claim bodies, report drafts or run logs.
    if ctx.scope == 'owner':
        item.update(goal=_text(row['goal']), next_move=_text(row['next_move']),
                    author_reason=_text(row['reason']))
        if item['work']['author_phase'] == 'blocked':
            import work_lifecycle
            blocker = work_lifecycle.view(row).get('blocked_by')
            if blocker:
                item['blocked_by'] = _text(blocker)
    return dict(ok=True, scope='conversation_forge', as_of=now.isoformat(), view='work',
                read_only=True, root=item, controls=[], facts={}, executions=[],
                total=None, offset=0, remaining=None, next=None,
                coverage='Linked card, task control and source manifest only. Null reporting_choice '
                         'means no choice recorded. Execution, liveness, '
                         'return eligibility and delivery not checked. Reading grants no new authority.')


def _read(base, ctx, *, view, root=None, group=None, cursor=None, limit=None, run_prefix=None):
    if not isinstance(ctx, RunContext) or not work_cases.enabled():
        raise ValueError('a bound Continuity turn is required')
    private = (ctx.scope == 'owner' and ctx.principal_id == 'praxis:self'
               and ctx.origin_chat_id is None and ctx.delivery_chat_id is None)
    if not private and not (ctx.kind == 'chat_turn' and ctx.origin_chat_id and ctx.principal_id != 'praxis:self'):
        raise ValueError('not a private self turn or source conversation')
    limit = 12 if limit is None else limit
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('limit must be 1..50')
    if view not in ('work', 'unified', 'reconciliation') or (view == 'work') != (root is not None):
        raise ValueError('specify root only and always for view=work')
    if group is not None and (view != 'unified' or group not in GROUPS):
        raise ValueError('group requires unified and a known group')
    if run_prefix is not None and (not private or view != 'reconciliation'
                                   or not ov._matches(r'[A-Za-z0-9_.-]{1,255}', run_prefix)):
        raise ValueError('run prefix requires private reconciliation')
    now = datetime.now(ov.UTC)
    fs = ov._Files(base, entry_budget=65536)
    exact = None
    if not private and view == 'work':
        if not isinstance(root, str):
            raise ValueError('invalid root')
        tid = root.removeprefix('forge:')
        if tid.startswith('code-'):
            return _dm_forge(fs, ctx, tid, now, cursor)
        exact = root.removeprefix('case:')
        if not exact.startswith('case-') or not ov._matches(ov.CARD, exact):
            raise ValueError('invalid case id')
    cards = _cards(fs, ctx, private, now, exact)
    if not private and fs.problems.get('cards.overflow'):
        raise ValueError('case census incomplete')
    items, controls, facts = _house(fs, now, cards, run_prefix or '', root) if private else ([], [], {})
    items.extend(cards.values())
    for item in items:
        item['key'] = item['kind'] + ':' + item['id']
    scope = 'private' if private else 'conversation_cases'
    audience = [scope, ctx.principal_id, ctx.scope, ctx.origin_chat_id, run_prefix]
    result = dict(ok=True, scope=scope, as_of=now.isoformat(),
                  controls=controls, facts=facts, view=view, read_only=True)
    if private:
        result.update(issues=dict(fs.problems), partial=bool(fs.problems), run_prefix=run_prefix)
    else:
        # Do not expose counts of damaged or unreadable cards belonging to other chats.
        result['coverage'] = 'readable matching cases only'
    if view == 'work':
        matches = [it for it in items if root in (it['key'], it['id'])]
        if len(matches) != 1:
            raise ValueError('unavailable or ambiguous root; use an exact key')
        item = matches[0]
        parts = item.pop('executions', [])
        page, info = _page(parts, [audience, view, item, controls], cursor, limit)
        return dict(result, root=item, executions=page, **info)
    def uncertain(item):
        return item['group'] == 'reconciliation' or bool(item.get('reconciliation_required'))
    visible = [it for it in items if it['group'] != 'closed' or uncertain(it)]
    def order(item):
        g = item['group']
        return (GROUPS.index(g) if g in GROUPS else len(GROUPS),
                ov._stamp(item.get('at')) or datetime.max.replace(tzinfo=ov.UTC), item['key'])
    visible.sort(key=order)
    counts = Counter(it['group'] for it in visible)
    recent = sum(1 for it in visible if (at := ov._stamp(it.get('at'))) and now - timedelta(hours=48) <= at <= now)
    result.update(counts=dict(counts), recent_48h=recent, needs_reconciliation_total=sum(map(uncertain, visible)))
    if view == 'reconciliation' or group == 'reconciliation':
        visible = list(filter(uncertain, visible))
    elif group:
        visible = [it for it in visible if it['group'] == group]
    for item in visible:
        if 'executions' in item:
            parts = item.pop('executions')
            item['execution_count'] = None if item.get('units_deferred') else len(parts)
    page, info = _page(visible, [audience, view, group, controls], cursor, limit)
    return dict(result, items=page, **info)


def read(base, ctx, **kwargs):
    try:
        value = _encode(_read(base, ctx, **kwargs))
        if credential_floor(value):
            raise ValueError('sensitive metadata')
        return value
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, OSError) as exc:
        # No raw file paths, malformed keys or other chats in a tool refusal.
        code = 'unavailable or inconsistent agenda; check view, group, root and limit'
        if isinstance(exc, ValueError) and str(exc) in ('changed selection; restart without cursor', 'invalid cursor'):
            code = str(exc)
        return _encode(dict(ok=False, error=code))
