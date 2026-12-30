"""Voluntary exit from an addressed turn. No timer, delivery or automatic choice.

The run binds machine IDs; TASK.md owns the decisions. No obligations inferred
from prose, a list in the agenda, a personal desk or a standalone background wake.
"""
from __future__ import annotations

import os
import re

import frame_language
from frame_language import text
import work_cases as cases
import work_desk
import work_lifecycle as work
import work_store as store


class MissingDecision(ValueError):
    """End only this attempt, without replaying the last model answer."""


def enabled():
    return cases.enabled() and os.getenv('PRAXIS_WORK_EXIT') == 'decision-v1'


def warning():
    return text('exit.warning')


def reply_available(ctx, channel):
    """Only a verified local inbox turn; an owner-direct route never grants this."""
    import agent
    import work_frame
    import work_loop
    return (enabled() and work_loop.reply_hand_enabled() and work_frame._audience(ctx, channel) == 'window'
            and callable(agent._TELETHON.get('window_work_reply')) and cases.available(ctx))


@frame_language.pinned
def after_reply(ctx, channel):
    if not reply_available(ctx, channel):
        return ''
    return text('work.reply.after')


@frame_language.pinned
def guide(ctx, channel=None):
    if not enabled() or ctx is None or work_desk.private(ctx):
        return ''
    parts = []
    if cases.available(ctx):
        if not ctx.work_id:
            if reply_available(ctx, channel):
                parts.append(text('work.reply.before'))
                if work.enabled():
                    parts.append(text('work.reply.forge'))
            parts.append(text('exit.accept'))
        parts.append(text('exit.case'))
    if work.enabled() and not ctx.work_id and ctx.kind in ('chat_turn', 'task_window', 'wake', 'coding_window'):
        parts.append(text('exit.forge'))
    return ('\n\n' + '\n'.join(parts + [text('exit.guide'), warning()])) if parts else ''


def bind(manager, ctx, key, root, *, kind='linked', revision=0):
    """A replay of this operation has the same subject. Never bind a private desk."""
    if not enabled() or ctx is None or work_desk.private(ctx):
        return
    pattern = re.compile(r'[hw]?code-[a-f0-9]{8}') if kind == 'event' else work.ROOT
    if isinstance(root, str) and pattern.fullmatch(root):
        manager.append_event_once(ctx.run_id, 'work_exit_subject', 'exit:' + work.digest([kind, key, root]),
                                  subject=root, source=kind, observed_revision=revision)


def _manual(notes, wid, owed):
    if notes is not None:
        notes.append(text('exit.manual_owed' if owed else 'exit.manual', wid=wid))


def _case(base, ctx, wid, *, slot=None, notes=None):
    row = store.card(wid, base=base, include_body=False)
    if not cases._valid(row, wid):
        if slot and not row:
            return text('exit.start', slot=slot)
        return text('exit.invalid', wid=wid)
    c = row['continuity']
    if slot:
        if c['slot'] != slot or c['source']['run_id'] != ctx.run_id:
            return text('exit.invalid', wid=wid)
    elif c.get('decided_by') != ctx.run_id or c.get('claim'):
        return text('exit.prefix', wid=wid, revision=row['revision'], report=c['report_required']) + text('exit.case')
    if row['status'] in ('done', 'cancelled', 'verifying'):
        return ''
    if row['status'] in ('ready', 'waiting') and (c['wait_for'] != 'manual' or c['reason'].strip()):
        if c['wait_for'] == 'manual':
            _manual(notes, wid, c['report_required'])
        return ''
    return text('exit.condition', wid=wid, revision=row['revision'])


def viable_wait(base, wait, *, pause=True):
    # A worker can already be stopped before the event pump sees its result.
    # A verified assignment alone cannot wake us on a silent publication.
    import work_receipts
    target = work_receipts.lookup(base, wait['task_id'], wait['agent_id'])
    if not target['verified'] or not work_receipts.matches_target(wait, target):
        return False
    result = work_receipts.recover(base, wait['task_id'], wait['agent_id'])
    if target['kind'] == 'verify' and result.get('reason') == 'missing_report':
        result = work_receipts.verify_exit(base, wait['task_id'], wait['agent_id'], before_binding=True)
    if not result.get('verified'):
        # A stopped critic can invalidate the route before the aggregate is ready.
        return ((target['kind'] == 'review' or result.get('reason') == 'missing_result')
                and work_receipts.pending_can_wake(base, target, pause=pause))
    outcome = work_receipts.Outcome.read(result)
    return (work_receipts.matches_target(wait, result) and not result.get('quiet')
            and (outcome.can_release_pause if pause else outcome.can_finish_wait))


def _route(base, row, *, strict_schedule=False, recheck=False):
    import agent
    import tasks
    import work_return
    control = base / 'memory/.forge/tasks' / row['root_id'] / 'control.json'
    if (not work_return._switches_open(base, control) or row.get('reconciliation')
            or row['author_phase'] != 'active' or not agent.linked_report_available()):
        return False
    proof = work._verified(work.task(base, row['root_id']))
    if proof['seal'] != row['start_seal']:
        return False
    if strict_schedule and (proof.get('promise') != row['report']['promise']
                            or proof['address'] != row['address'] or proof.get('reporting_choice') is not True):
        return False
    reserved = set(work.claim_keys(row.get('claim')))
    if any(w.get('verified') and w.get('root') == row['root_id'] and not w.get('barrier_id')
           and viable_wait(base, w, pause=False) for w in row['waits'].values()):
        return True
    group = work.barrier.view(row, base)
    if (group and group['missing'] and group['state'] in ('pending', 'cancelled')
            and not group['held_quiet'] and not group['ready_revision']
            and all(viable_wait(base, row['waits'][t], pause=False) for t in group['missing'])):
        return True
    if work.barrier.page(row, [k for k, item in row['results'].items() if k not in reserved
                              and work.eligible(item) and not item.get('polls')]):
        return True
    for t in tasks.list_open(strict=strict_schedule, missing_ok=not recheck):
        if (t.get('kind') != 'linked_window' or t.get('target') != row['root_id']
                or t.get('claim') or t.get('author') != 'praxis' or t.get('recur')
                or t.get('linked', {}).get('seal') != row['start_seal']
                or not t['goal'].startswith('linked-window:' + row['root_id'] + ' ')):
            continue
        if strict_schedule:
            # AlarmClock.fire_linked will not adopt a bare or foreign alarm.
            # A promised return must belong to this exact inbox turn.
            source = row['report']['promise']['source']
            issued = t['linked'].get('origin') or {}
            if (t.get('helene_origin') != dict(room=source['chat_id'], owner_stamp=source['owner_stamp'])
                    or issued.get('run_id') != source['run_id'] or issued.get('tool') != 'remind_self'
                    or any(t.get(k) for k in ('work_id', 'after_run', 'after_forge')) or tasks.when_trouble(t)):
                continue
        return True
    return False


def _linked(base, ctx, root, *, source=False, poll=0, notes=None):
    import work_reporting
    row = work.read(base, root)
    if not row or not work.admit(row, ctx):
        return text('exit.invalid', wid=root)
    last = work.last_decision(row) or {}
    prefix = text('exit.prefix', wid=root, revision=row['revision'], report=work_reporting.state(row) or '—')
    if last.get('unverified') or row.get('reconciliation'):
        return prefix + text('exit.reconcile')
    # The desktop delivers the exact report_text only after the deciding turn
    # ends. A saved draft is not a receipt and must not force another send.
    if last:
        entry = row['history'][last['revision'] - 1]
        mine = entry['origin']['run_id'] == ctx.run_id
        if mine and last['action'] in ('defer', 'block') and poll >= last['revision']:
            return prefix + text('exit.new_data')
        if mine and last.get('condition') == 'manual':
            _manual(notes, root, work_reporting.pending(row))
            if notes is not None:
                import tasks
                for alarm in tasks.list_open():
                    if (alarm.get('kind') == 'linked_window' and alarm.get('target') == root
                            and not alarm.get('claim') and alarm.get('linked', {}).get('seal') == row['start_seal']):
                        notes.append(text('exit.armed', root=root, alarm=alarm['id']))
            return ''
        if mine and last['action'] == 'defer' and last.get('condition') not in ('pending', 'met'):
            return prefix + text('exit.stale')
        if mine and last['action'] in ('finish', 'drop', 'block', 'defer'):
            return ''
        if mine and last['action'] == 'continue':
            claim = row.get('claim') or {}
            if poll >= last['revision'] or any(s['revision'] > last['revision'] for s in claim.get('supplements', ())):
                return prefix + text('exit.new_data')
            if _route(base, row):
                return ''
            return prefix + text('exit.no_route') + ' ' + text('exit.forge')
    elif source and not poll and row['source_run'] == ctx.run_id and _route(base, row):
        return ''  # Explicit acceptance + next move + a separately armed return.
    return prefix + text('exit.forge')


def legacy(ctx):
    return (enabled() and getattr(ctx, 'kind', None) == 'task_window'
            and bool(ctx.work_id and ctx.work_alarm_id) and not cases.private_return(ctx.work_id))


@frame_language.pinned
def pending(base, ctx, manager, *, deciding=False, except_id=None, notes=None):
    """Re-read just this run and its exact cards, including after a restart."""
    if (not enabled() or getattr(ctx, 'kind', '') not in ('chat_turn', 'task_window', 'wake', 'coding_window')
            or work_desk.private(ctx)):
        return ''
    from work_return import _LINKED_GOAL
    problems = []
    wid = ctx.work_id
    if cases.is_case_id(wid) and wid != except_id and not ctx.work_alarm_id:
        problems.append(_case(base, ctx, wid, notes=notes))
    if legacy(ctx) and not deciding:
        row = store.card(wid, base=base, include_body=False) or {}
        import work_loop
        status = row.get('status')
        if (row.get('decision_run') != ctx.run_id or status not in ('waiting', 'blocked', 'done')
                or (status == 'waiting' and (work_loop.taken(ctx.run_id) or {}).get('action') != 'wait')):
            problems.append(text('exit.legacy', wid=wid))
    subjects = {}
    polls = {}
    if ctx.kind == 'task_window' and ctx.principal_id == 'praxis:self':
        match = _LINKED_GOAL.fullmatch(ctx.goal or '')
        if match:
            subjects[match[1]] = 'linked'
    for e in manager.iter_events(ctx.run_id, strict=True):
        if e['kind'] == 'work_exit_subject':
            subjects.setdefault(e['subject'], e['source'])
            if e['source'] == 'poll':
                polls[e['subject']] = e['observed_revision']
    for root, kind in subjects.items():
        if root == except_id:
            continue
        if kind == 'event':
            # Local cases are keyed by the verified desk ingress, not by a
            # Telegram message number or an arbitrary window's current run ID.
            wid = cases.case_id(ctx, root)
            if wid != except_id:
                problems.append(_case(base, ctx, wid, slot=root, notes=notes))
        else:
            problems.append(_linked(base, ctx, root, source=kind == 'accept',
                                    poll=polls.get(root, 0), notes=notes))
    if any(problems):
        import tasks
        for t in tasks.list_open():
            if (t.get('creator_run') == ctx.run_id and t.get('kind') in ('wake', 'window')
                    and not any(t.get(k) for k in ('work_id', 'linked', 'after_forge', 'claim'))):
                problems.append(text('exit.clock', alarm=t['id'], kind=t['kind']))
    return '\n'.join(filter(None, problems))


@frame_language.pinned
def before_seal(base, ctx, manager, key):
    """Don't strand another subject behind close-only permissions."""
    if enabled() and (other := pending(base, ctx, manager, except_id=key)):
        raise work.Conflict(text('exit.sibling') + ' ' + other)


@frame_language.pinned
def footer(base, ctx, manager, tools):
    if not enabled() or not tools or ctx is None:
        return ''
    from tool_offerings import local_function_names
    names = local_function_names(tools)
    if not names.intersection({'work', 'end_turn', 'task_control', 'coding_session', 'call'}):
        return ''
    notes = []
    issue = pending(base, ctx, manager, notes=notes)
    if not issue and not notes:
        return ''
    if issue:
        notes.append(issue)
        if 'coding_session' not in names and work.enabled() and not ctx.work_id:
            notes.append(text('exit.no_session'))
        if 'remind_self' not in names and work.enabled() and not ctx.work_id:
            notes.append(text('exit.no_clock'))
        if 'work' not in names and 'call' in names and cases.available(ctx):
            notes.append(text('exit.wrapper'))
    notes.append(warning())
    if legacy(ctx):
        notes.append(text('exit.legacy_end'))
    elif 'end_turn' in names:
        notes.append(text('exit.end'))
    elif (ctx.goal or '').startswith('forge-event: code-'):
        notes.append(text('exit.end_text'))
    elif 'task_control' in names:
        notes.append(text('exit.end_task'))
    return text('exit.footer', details='\n'.join(notes))


@frame_language.pinned
def refused(base, ctx, manager, *, deciding=False):
    if not (issue := pending(base, ctx, manager, deciding=deciding)):
        return ''
    return text('exit.refused', issue=issue) + '\n' + warning()


@frame_language.pinned
def feedback(base, ctx, manager, response, *, pointers=False):
    """Only failed exit attempts spend this allowance. Never requeue a wake."""
    import work_loop
    calls = [b for b in response.blocks if b['type'] in ('tool_use', 'tool_use_fragment')]
    deciding = False
    if calls:
        if len(calls) != 1 or calls[0]['type'] != 'tool_use' or not calls[0].get('id'):
            return None
        name, args = calls[0].get('name'), calls[0].get('input')
        if pointers and name == 'call' and isinstance(args, dict):
            import tool_offerings
            name = tool_offerings.pointer_target(args)
            if name == 'task_control':
                try:
                    args = tool_offerings.parse_call_args(args.get('args_json'))
                except (ValueError, RecursionError):
                    args = {}
        if name not in ('end_turn', 'task_control'):
            return None
        deciding = name == 'task_control'
        if deciding and legacy(ctx):
            args = args if isinstance(args, dict) else {}
            field = {'done': 'evidence', 'wait': 'wake_on', 'blocked': 'blocker'}.get(
                str(args.get('action') or '').strip().lower())
            deciding = bool(field and str(args.get(field) or '').strip())
    if not (note := refused(base, ctx, manager, deciding=deciding)):
        return None
    journal = list(manager.iter_events(ctx.run_id, strict=True))
    count = sum(e['kind'] == 'work_exit_refused' for e in journal)
    output = next(e for e in reversed(journal) if e['kind'] == 'model_output')
    manager.append_event(ctx.run_id, 'work_exit_refused', attempt=count + 1, missing=note,
                         refused_model=output['call_id'], exhausted=count >= work_loop.budget())
    if count >= work_loop.budget():
        raise MissingDecision('work decision missing after closing corrections; inspect work_exit_refused')
    if calls:
        return [dict(type='tool_result', tool_use_id=calls[0]['id'], is_error=True, content=note)]
    return [dict(type='text', text=note)]


def exhausted(journal):
    """A later private decision may use the proven presentation, not an arbitrary failure."""
    final = next((e for e in reversed(journal) if e['kind'] == 'status_changed'), {})
    if final.get('to_status') != 'failed' or not (final.get('details') or {}).get('decision_exhausted'):
        return False
    before = journal[:final['seq'] - 1]
    if not before or before[-1]['kind'] != 'work_exit_refused' or not before[-1].get('exhausted'):
        return False
    output = next((e for e in reversed(before) if e['kind'] == 'model_output'), {})
    return (bool(output) and output['call_id'] == before[-1]['refused_model'] and
            all(e['kind'] == 'model_completed' and e.get('call_id') == output['call_id']
                for e in before[output['seq']:-1]))
