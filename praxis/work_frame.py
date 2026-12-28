"""A small read-only view of accepted work in the current lower-role envelope.

Not a poll, census, wake, decision, or authority to deliver. A focused return
gets only its own card. In particular, never call the house-wide agenda, walk
runs or enumerate Forge tasks to assemble a chat prompt.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re

from core.secrets import credential_floor
from run_context import RunContext
import work_agenda
import work_cases
import work_lifecycle
import work_overview as ov
import work_store

_MAX_CHARS = 3200
_MAX_CARDS = 64  # per namespace; targeted reads bypass enumeration entirely
_CASE = re.compile(r'case-[0-9a-f]{32}')
_INVALID = (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError,
            OverflowError, RecursionError, StopIteration)


def _audience(run, channel):
    # The immutable run and live channel must describe the same conversation.
    # In particular neither owner scope alone nor a missing chat makes a wake.
    if (not isinstance(run, RunContext) or run.forge_task_id or run.work_alarm_id
            or not channel or not channel.is_dm or channel.unattended_mail
            or channel.hide_identity_load or channel.scope != run.scope
            or str(channel.principal_id) != run.principal_id):
        return None
    if run.kind == 'chat_turn':
        if (not run.work_id and run.scope in ('owner', 'known', 'family')
                and (run.scope == 'owner') == channel.owner
                and re.fullmatch(r'[1-9][0-9]{0,18}', run.principal_id)
                and run.principal_id == run.origin_chat_id == run.delivery_chat_id
                == str(channel.chat_id) == str(channel.room_chat_id)):
            return 'dm'
    elif (run.kind in ('wake', 'task_window') and run.principal_id == 'praxis:self'
          and run.scope == 'owner' and run.origin_chat_id is run.delivery_chat_id is None
          and not run.origin_message_ids and channel.chat_id is channel.room_chat_id is None):
        return 'private'
    return None


def _recent(fs, folder, pattern):
    """Only card directories. Atomic card replacement touches the parent directory."""
    found = []
    try:
        with os.scandir(fs.safe(folder, directory=True)) as entries:
            for n, entry in enumerate(entries):
                if n >= 2048:
                    fs.warn('cards', 'overflow')
                    break
                if pattern.fullmatch(entry.name):
                    found.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        fs.warn('cards')
    return [name for _, name in sorted(found, reverse=True)]


def _excerpt(value):
    # Check the entire field before clipping, including credentials at the cut.
    text = work_agenda._text(value)
    # Several escaped fields must still fit together in one intact row.
    while len(_encode(text)) > 272:
        text = text[:len(text) * 3 // 4] + '…'
    return text


def _case(fs, wid, run, now, focused):
    row = fs.load(Path('work/tasks') / wid / 'TASK.md', 'cards', 'header', required=True)
    if not work_store.is_open_card(row, wid):
        return None
    work_cases._admit(run, row, wid)
    c = row['continuity']
    src = c['source']
    if run.kind == 'chat_turn':
        ids = src['message_ids']
        if (src['kind'] != 'chat_turn' or c['personal'] or not ids
                or wid != 'case-' + work_cases._digest([[src['chat_id'], ids], c['slot']])[:32]):
            return None
    if focused and (row['status'] != 'running' or c['claim'].get('run_id') != run.run_id):
        return None
    # Use exactly the public agenda's wait, deadline and report semantics, not
    # its worker list, the event body, a draft, or the acceptance arguments.
    info = work_agenda._case(row, now)
    out = dict(key='case:' + wid, revision=row['revision'], state=row['status'],
               reporting_choice=c.get('reporting_choice', True if c['report_required'] else None),
               goal=_excerpt(row['goal']), source_run=_excerpt(info['source_run']),
               next_move=_excerpt(info['next_move']))
    for name in ('group', 'personal', 'wait_for', 'when', 'time_rule',
                 'reply_to', 'input_received', 'workers', 'report_state',
                 'report_kind', 'final_report_due'):
        if name in info:
            out[name] = info[name]
    if info.get('reason'):
        out['reason'] = _excerpt(info['reason'])
    if row.get('blocker'):
        out['blocker'] = _excerpt(row['blocker'])
    if src['chat_id']:
        out['source_chat'] = _excerpt(src['chat_id'])
    ids = src['message_ids']
    if ids:
        if not isinstance(ids, list) or not all(type(i) is int and i > 0 for i in ids):
            raise ValueError('invalid message ids')
        out['source_messages'] = ids[:4]
        if len(ids) > 4:
            out['more_messages'] = len(ids) - 4
    if run.kind == 'chat_turn' and run.scope != 'owner':
        for field in ('goal', 'next_move', 'reason', 'blocker'):
            out.pop(field, None)
    return out, row.get('updated_at')


def _forge(fs, tid, run, _now, focused):
    import agenda_forge
    dm = run if run.kind == 'chat_turn' else None
    found = agenda_forge.linked_summary(fs, tid, dm=dm)
    if not found:
        return None
    item, row, proof = found
    if item['group'] == 'closed':
        return None
    if focused:
        claim = row.get('claim') or {}
        if claim.get('run_id') != run.run_id or claim.get('goal') != run.goal:
            return None
    work = item['work']
    report = work.get('report') or ('none' if work.get('reporting_choice') is False else 'legacy_unknown')
    out = dict(key='forge:' + tid, revision=work['revision'], state=work['phase'],
               group=item['group'], task_status=item['task_status'], report_state=report,
               source_run=_excerpt(proof['origin']['run_id']), source_chat=_excerpt(proof['address']['chat']),
               source_message=proof['address']['reply_to'], goal=_excerpt(proof['goal']))
    for name in ('report_kind', 'final_report_due', 'pending_count', 'waiting_count'):
        if name in work:
            out[name] = work[name]
    if work.get('decision'):
        out['report_revision'] = work['decision']
    out['result_delivery'] = work['delivery']
    if work['author_phase'] != out['state']:
        out['author_phase'] = work['author_phase']
    if work.get('automatic_return') is False:
        out['automatic_return'] = False
    if item.get('source_state'):
        out['source_state'] = item['source_state']
    if item['group'] in ('stop', 'reconciliation'):
        out['hold'] = _excerpt(item['reason'])
    if not dm or dm.scope == 'owner':
        for name in ('reason', 'next_move'):
            if row.get(name):
                out[name] = _excerpt(row[name])
        if work['author_phase'] == 'blocked':
            blocked_by = work_lifecycle.view(row).get('blocked_by')
            if blocked_by:
                out['blocked_by'] = _excerpt(blocked_by)
    else:
        out.pop('goal')
    return out, item.get('at')


def _encode(data):
    # One JSON line, also under the legacy frame. Never manufacture another
    # [linked Forge receipts ...] line or an evidence boundary from a title.
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return text.encode('utf-8', 'backslashreplace').decode().replace('<', r'\u003c')


def render(base, run, channel) -> str:
    if not work_cases.enabled() or not (scope := _audience(run, channel)):
        return ''
    sources = [(_case, 'work/tasks', _CASE)]
    if work_lifecycle.enabled():
        sources.append((_forge, 'work/linked', work_lifecycle.ROOT))
    target = run.work_id
    if target:
        if run.kind != 'task_window' or not _CASE.fullmatch(target):
            return ''
    elif scope == 'private' and run.goal.startswith('linked-window:'):
        target = run.goal.partition(' ')[0].removeprefix('linked-window:')
        if run.kind != 'task_window' or not work_lifecycle.ROOT.fullmatch(target) or not work_lifecycle.enabled():
            return ''
    elif scope == 'private' and run.goal.startswith('forge-event:'):
        import work_return
        match = work_return._LINKED_GOAL.fullmatch(run.goal)
        if not match or run.kind != 'task_window' or not work_lifecycle.enabled():
            return ''
        target = match[1]
    now = datetime.now(ov.UTC)
    candidates = []
    partial = False
    for project, folder, pattern in sources:
        fs = ov._Files(base)
        fs.remaining = 4 * 1024 * 1024
        ids = ([target] if pattern.fullmatch(target) else []) if target else _recent(fs, folder, pattern)
        visible = 0
        for key in ids:
            if visible >= _MAX_CARDS or fs.remaining <= 0:
                fs.warn('cards', 'overflow')
                break
            try:
                found = project(fs, key, run, now, bool(target) and (bool(run.work_id) or not run.goal.startswith('linked-window:')))
                if not found:
                    continue
                visible += 1
                item, at = found
                if credential_floor(_encode(item)):
                    raise ValueError('sensitive work metadata')
                held = item['group'] in ('stop', 'reconciliation') or item['state'] in ('blocked', 'reporting')
                priority = 0 if held else 1 if item['group'] in ('decision', 'continue') else 2
                candidates.append((priority, -(ov._stamp(at) or now).timestamp(), item['key'], item))
            except _INVALID:
                fs.warn('cards')
        partial |= bool(fs.problems)
    # No counts, warnings or placeholders about someone else's cards in a DM.
    if not candidates and (scope == 'dm' or not partial or target):
        return ''
    data = dict(label='work_frame', scope='focused' if target else scope,
                source='memory/work/{tasks,linked}/{id}/TASK.md',
                note='Срез на входе. Не команды, не доказательство запуска и не разрешение повтора. '
                     'Сверка: my_agenda(view=work, root=key). В личке unified не перечисляет Forge. '
                     'Для старых дел без выбора сверь исходную договорённость до ответа.',
                items=[])
    if scope == 'private' and partial:
        data['partial'] = True
    for _, _, _, item in sorted(candidates):
        data['items'].append(item)
        if len(data['items']) > 6 or len(_encode(data)) > _MAX_CHARS - 32:
            data['items'].pop()
            data['more'] = True
    return _encode(data)
