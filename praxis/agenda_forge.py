"""Private Forge inventory and exact source-DM reads of linked cards.

Never materialize a missing card, replay a poll, inspect live custody or open an outbox.
Summary items contain only fixed labels, validated IDs, counts and normalized
timestamps. The internal row and proof are never tool results.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path

from run_context import RUN_STATUSES, RunContext
from run_manager import SCHEMA as RUN_SCHEMA
import work_lifecycle as life
import work_overview as ov

_LINKED = Path('work/linked')
_TERMINAL = {'done', 'abandoned', 'failed', 'stopped', 'cancelled'}
_KINDS = {'agents': 'worker', 'verifications': 'verify', 'processes': 'process'}


def _linked(fs, tid):
    if not ov._matches(life.ROOT, tid):
        return None
    row = fs.load(_LINKED / tid / 'TASK.md', 'linked', 'header', required=True)
    record = fs.load(ov.FORGE / tid / 'task.json', 'forge', required=True)
    if row is None or record is None:
        return None
    try:
        row = life.validate(row, tid)
        proof = life._verified(record)
        if (record['id'] != tid or proof['seal'] != row['start_seal']
                or proof['origin']['run_id'] != row['source_run'] or proof['address'] != row['address']
                or proof['durable_source'] is not row['durable_source']
                or row['history'][0]['action'] != 'accept' or row['history'][0]['origin'] != proof['origin']
                or row['goal'] != proof['goal'] or row['criteria'] != proof['criteria']
                or proof.get('promise') != (row.get('report') or {}).get('promise')):
            raise ValueError('changed start')
        # No base: the barrier describes the recorded bundle, not a fresh
        # validation of frozen trees, supervisor locks or remote processes.
        view = life.view(row)
        choice = view['last_decision'] or {}
        author = view['author_phase']
        # Only a verified defer condition can lift a pause without another
        # authored decision. A stale active projection must not erase a block.
        decided = life.CHOICES.get(choice.get('action')) if choice else 'active'
        released = decided == 'deferred' and choice.get('condition') == 'met' and author == 'active'
        if (type(view['revision']) is not int or view['revision'] < 1 or choice.get('unverified')
                or (author != decided and not released)
                or view['delivery_state'] not in ('idle', 'ready', 'reserved', 'presented', 'settled',
                                                  'retryable', 'needs_reconciliation')):
            raise ValueError('invalid lifecycle')
        work = dict(phase=view['phase'], author_phase=author, revision=view['revision'],
                    delivery=view['delivery_state'], reserved=bool(view['reserved_run']),
                    pending_count=view['pending_count'], waiting_count=len(view['waiting_for']))
        work['report_required'] = bool(view.get('report_required'))
        reporting = proof.get('reporting_choice', True if work['report_required'] else None)
        if (('reporting_choice' in proof and reporting is not work['report_required'])
                or ('reporting_choice' in row and row['reporting_choice'] is not reporting)):
            raise ValueError('changed reporting choice')
        work['reporting_choice'] = reporting
        if view.get('automatic_return') is False or author == 'blocked':
            work['automatic_return'] = False
        if view.get('report_kind') == 'blocker' and view.get('final_report_due') is True:
            work.update(report_kind='blocker', final_report_due=True)
        if row.get('claim'):
            import work_return
            work_return._verify_membership(row['claim'], row)
        work['awaiting_decision'] = any(life.eligible(i) or (
            i.get('shown') and not i.get('decision') and not i.get('superseded'))
            for i in row['results'].values())
        if view.get('report_required'):
            work.update(report=view['report_state'], decision=view['report_revision'])
        barrier = view.get('return_barrier')
        if barrier:
            work['return_barrier'] = dict(state=barrier['state'], selected=barrier['selected'],
                held_quiet=barrier['held_quiet'], ready_revision=barrier['ready_revision'],
                targets=len(barrier['targets']), received=len(barrier['received']))
        return work, row, proof, record
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError, OverflowError, StopIteration):
        fs.warn('linked', 'unverified')
        return None


def _card(fs, tid):
    linked = _linked(fs, tid)
    if not linked:
        return {'phase': 'uncertain', 'invalid': True}, None
    work, row, _, _ = linked
    if row.get('durable_source') and ov._matches(r'run-[A-Za-z0-9._-]{1,251}', row['source_run']):
        work['_source'] = row['source_run']
    if row.get('claim'):
        work['_reservation'] = (row['claim']['run_id'], row['claim']['goal'])
    return work, ov._stamp(row['updated_at'])


def _state(task, work, fence, states, partial):
    phase, status = work.get('phase'), task['status']
    barrier = work.get('return_barrier', {})
    if fence in ('stop', 'pause'):
        return 'stop', fence, 'Forge control in force; not proof of process exit.'
    if work.get('report') in ('queued', 'unknown'):
        return 'reconciliation', 'reporting', 'Check the existing report receipt; do not resend.'
    if status == 'lost':
        return 'reconciliation', 'lost', 'Lost from view; neither closure nor proof of exit.'
    if partial:
        return 'reconciliation', 'uncertain', 'Incomplete or inconsistent Forge records.'
    if phase == 'reporting':
        return 'decision', phase, 'The decision still has a report obligation.'
    if phase in life.CLOSED:
        if (work['pending_count'] or work['waiting_count'] or work['reserved']
                or work.get('report') == 'owed' or states & ov.LIVE):
            return 'reconciliation', phase, 'Authored closure with outstanding observations.'
        return 'closed', phase, 'Linked decision only; no inference about delivery or process exit.'
    if status in _TERMINAL:
        return 'reconciliation', status, 'Terminal Forge marker with outstanding work.'
    if phase in life.PAUSED:
        return 'waiting', phase, 'Authored hold; no automatic continuation implied.'
    if work.get('reserved'):
        return 'waiting', 'reserved', 'Return already reserved.'
    if work.get('awaiting_decision'):
        return 'decision', phase, 'Recorded result awaits assessment.'
    if barrier.get('state') in ('pending', 'cancelled'):
        return 'waiting', 'barrier', 'No release of the complete set recorded.'
    if phase in ('waiting', 'ready'):
        return 'waiting', phase, 'Recorded wait or muted result; no release inferred.'
    if states & ov.LIVE or status == 'submitted':
        state = 'execution' if states & ov.LIVE else status
        return 'waiting', state, 'Recorded execution or submission; liveness not checked.'
    if phase == 'active':
        return 'continue', phase, 'Accepted linked work.'
    return 'decision', 'active', 'Open Forge marker; current intent and liveness not established.'


def _dm_source(fs, ctx, proof, record):
    """Check the accepting turn, not just the Forge narration address.

    A Telegram DM is a bare positive peer. Never strip a topic suffix, turn a
    group sender into a DM, or infer a principal from a chat. The manifest
    location is determined by creation, not by the date encoded in a run ID.
    """
    if not isinstance(ctx, RunContext) or ctx.kind != 'chat_turn':
        return None
    chat = ctx.origin_chat_id
    if (ctx.scope not in ('owner', 'family', 'known') or not ov._matches(r'[1-9][0-9]{0,18}', chat)
            or int(chat) >= 1 << 63 or chat != ctx.principal_id or chat != ctx.delivery_chat_id):
        return None
    addr, source, origin = proof['address'], record['run_context'], proof['origin']
    rid = origin['run_id']
    if (proof['durable_source'] is not True or record.get('origin_chat') != chat
            or addr.get('channel') != 'telegram' or addr.get('room') != chat or addr['topic'] is not None
            or addr['scope'] != ctx.scope or addr['chat'] != chat or addr['delivery_chat'] != chat
            or type(addr['reply_to']) is not int or addr['reply_to'] not in addr['messages']
            or not all(type(mid) is int and mid > 0 for mid in addr['messages'])
            or ('promise' in proof and proof['promise']['principal'] != chat)
            or not ov._matches(r'run-[A-Za-z0-9._-]{1,251}', rid)
            or origin['call_key'] != life.digest([rid, origin['call_id']])):
        return None
    month = datetime.fromisoformat(source['created_at']).strftime('%Y-%m')
    directory = Path('runs') / month / rid
    manifest = fs.load(directory / 'manifest.json', 'runs_manifest', required=True)
    expected = dict(kind='chat_turn', run_id=rid, principal_id=chat, scope=ctx.scope,
                    origin_chat_id=chat, delivery_chat_id=chat, origin_message_ids=addr['messages'],
                    context_snapshot=(Path('memory') / directory / 'context.md').as_posix(),
                    created_at=source['created_at'])
    # A JSON fingerprint distinguishes e.g. true from message id 1.
    fingerprint = life.digest(expected)
    if (not manifest or manifest.get('schema') != RUN_SCHEMA
            or manifest.get('status') not in RUN_STATUSES
            or any(life.digest({k: data[k] for k in expected}) != fingerprint
                   for data in (source, manifest['context']))):
        return None
    return manifest['status']


def _control(fs, tid):
    path = ov.FORGE / tid / 'control.json'
    fence = (fs.load(path, 'control') or {}).get('action')
    if fs.present(path) and fence not in ('stop', 'pause', 'resume'):
        fs.warn('control', 'unknown')
    return fence


def _uncertain(task, work):
    return (work.get('invalid') or work.get('delivery') in ('retryable', 'needs_reconciliation')
            or work.get('return_barrier', {}).get('state') == 'needs_reconciliation'
            or task.get('self_review') or task.get('coordinator_task_id') or task.get('coordinator_review_id')
            or task.get('finish_unknowns') or task['status'] == 'unknown')


def linked_summary(fs, tid, *, dm=None):
    """One validated root for the frame or explicit detail. No execution census.

    Omit dm only inside a private self view. The row and start proof are for
    selective rendering by the caller, not for wholesale display in a DM.
    """
    linked = _linked(fs, tid)
    if not linked:
        return None
    work, row, proof, task = linked
    source_state = None
    if dm is not None:
        try:
            source_state = _dm_source(fs, dm, proof, task)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            return None
        if not source_state:
            return None
    if task.get('status') not in ('active', 'submitted', 'lost', *_TERMINAL):
        task = dict(task, status='unknown')
    before = sum(fs.problems.values())
    fence = _control(fs, tid)
    partial = _uncertain(task, work) or sum(fs.problems.values()) != before
    group, state, reason = _state(task, work, fence, set(), partial)
    if group == 'continue':
        reason = 'Accepted linked work. No execution or automatic return inferred.'
    item = dict(kind='forge', id=tid, work=work, group=group, state=state, reason=reason,
                task_status=task['status'], units=None, units_deferred=True)
    at = ov._stamp(row['updated_at'])
    if at:
        item['at'] = at.isoformat()
    if source_state:
        item['source_state'] = source_state
        if source_state != 'done' and group in ('decision', 'continue'):
            item.update(group='reconciliation' if source_state in ('in_doubt', 'failed', 'cancelled') else 'waiting',
                        reason='Accepting turn not recorded done; check return and report prerequisites.')
    if partial or item['group'] == 'reconciliation' or work.get('report') in ('queued', 'unknown'):
        item['reconciliation_required'] = True
    return item, row, proof


def _swarm(fs, tid):
    """Saved plan only; refresh mutates the plan and polls agents."""
    plan = fs.load(ov.FORGE / tid / 'swarm.json', 'swarm')
    if not plan:
        return None
    nodes = plan.get('nodes')
    if (plan.get('version', 1) not in (1, 2) or not isinstance(nodes, list) or not nodes
            or any(not isinstance(node, dict) or not ov._matches(r'[A-Za-z0-9_.-]{1,64}', node.get('id'))
                   or not ov._matches(r'[a-z_]{1,32}', node.get('status'))
                   or not isinstance(node.get('deps', []), list) for node in nodes)):
        fs.warn('swarm')
        return None
    accepted = {n['id'] for n in nodes if n['status'] == 'done' and ov._matches(ov.HASH, n.get('result_sha256'))
                and n.get('accepted_sha256') == n['result_sha256']}
    return dict(recorded_states=dict(Counter(n['status'] for n in nodes)),
                waiting_for_inputs=sum(n['status'] == 'pending' and any(
                    not isinstance(d, str) or d not in accepted for d in n.get('deps', [])) for n in nodes),
                stop_unconfirmed=sum(bool(n.get('mesh_cancel')) and
                    ov._mapping(n['mesh_cancel']).get('state') != 'confirmed' for n in nodes))


def _item(fs, tid, tasks, children, reviews, work, at, incomplete, *, defer_units=False):
    before = sum(fs.problems.values())
    task = tasks.get(tid, {'status': 'unknown'})
    fence = _control(fs, tid)
    executions = []
    for r in reviews:
        entry = dict(kind='review', task=tid, id=r['id'], state='recorded', author_disposition=r['decision'])
        for name in ('review_task', 'verify_task'):
            if r.get(name) in children:
                entry[name] = r[name]
                entry[name + '_status'] = tasks[r[name]]['status']
        executions.append(entry)
    counts = Counter()
    for key in ([] if defer_units else [tid, *sorted(children)]):
        for category, kind in _KINDS.items():
            for unit in ov._units(fs, key, category, metadata_only=True):
                counts[unit['state']] += 1
                executions.append(dict(kind=kind, **{k: unit[k] for k in (
                    'task', 'id', 'state', 'observed', 'execution', 'artifact') if k in unit}))
    swarm = _swarm(fs, tid)
    partial = bool(incomplete or sum(fs.problems.values()) != before or _uncertain(task, work)
                   or 'unknown' in counts
                   or any(tasks[c]['status'] == 'lost' or tasks[c].get('finish_unknowns') for c in children)
                   or (work.get('phase') in life.CLOSED and any(tasks[c]['status'] not in _TERMINAL for c in children)))
    group, state, reason = _state(task, work, fence, set(counts), partial)
    item = dict(kind='forge', id=tid, group=group, state=state, reason=reason,
                task_status=task['status'], units=dict(counts), executions=executions)
    if defer_units:
        item.update(units=None, units_deferred=True)
    if partial or task['status'] == 'lost' or work.get('report') in ('queued', 'unknown'):
        item['reconciliation_required'] = True
    if swarm:
        item['swarm'] = swarm
    if work:
        if '_source' in work:
            item['source_run'] = work.pop('_source')
        if '_reservation' in work:
            rid, item['_claim_goal'] = work.pop('_reservation')
            item['run_ids'] = [rid]
        item['work'] = work
    if children:
        item.update(linked=sorted(children)[:12], linked_count=len(children))
    stamp = at or task.get('at')
    if stamp:
        item['at'] = stamp.isoformat()
    return item


def collect(fs, now, *, detail=None, selected=None):
    """No recency filter. A live child of a terminal coordinator remains visible."""
    tasks = ov._tasks(fs, inventory=True)
    linked = set(fs.ids(_LINKED, life.ROOT.pattern, 'linked'))
    linked.update(tid for tid, t in tasks.items() if t.get('linked'))
    roots = linked | {tid for tid, t in tasks.items() if t['status'] not in _TERMINAL or t.get('finish_unknowns')}
    parents = {tasks[tid].get('coordinator_task_id') for tid in roots if tid in tasks
               and ov._matches(ov.TASK, tasks[tid].get('coordinator_task_id'))}
    roots.update(parents.intersection(tasks))
    reviews, joins, children, incomplete = ov._families(fs, tasks, roots, linked, metadata_only=True)
    items = []
    for tid in sorted(roots - children):
        work, at = _card(fs, tid) if tid in linked else ({}, None)
        # A lost root is already a reconciliation item. Don't parse hundreds
        # of MiB of old result bodies just to rediscover that on every page.
        defer = (selected is not None and tid not in selected and tid not in linked and not joins[tid]
                 and tasks.get(tid, {}).get('status') == 'lost' and detail not in (tid, 'forge:' + tid))
        items.append(_item(fs, tid, tasks, joins[tid], reviews[tid], work, at, tid in incomplete, defer_units=defer))
    return items
