"""One local owner case per scheduler pass; a durable run owns its own recovery.

The dispatcher lease spans reservation through handoff and the private turn. A
card lock never spans execution. An empty return is not a case decision.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import sqlite3
import time

from core.secrets import credential_floor
from deskd import freeze, rooms
import frame_language
import owner_stop
import run_context
import run_manager
import work_cases as cases
import work_origin
import work_store as store

log = logging.getLogger('helene.case_dispatch')
_RECORD_ERRORS = (OSError, ValueError, KeyError, TypeError, run_manager.RunError,
                  store.WorkConflict, sqlite3.Error)
_ATTACHMENTS = 'memory/.control/desk_inbox/attachments/'


def forge_pairs() -> set[tuple[str, str]]:
    """These specific completions belong here, not in a second generic wake."""
    pairs = set()
    for row in cases.rows():
        try:
            c = row['continuity']
            if row['status'] == 'blocked' and c.get('lost_worker'):
                # This bundle can no longer consume any member. Another active
                # selector can still own a key; otherwise return it to the pump.
                continue
            pairs.update((m['forge_task'], m['forge_agent']) for m in cases.forge_workers(c))
        except (ValueError, KeyError, TypeError):
            log.warning('Continuity: invalid worker selection [%s]', row['id'])
    return pairs


def _forge_event(row):
    from forge import FocusChildConflict
    receipt = cases.forge_receipt(row)
    if receipt is None:
        raise FocusChildConflict('invalid_workers')
    reserved = row['continuity']['event']
    if reserved and receipt != reserved:
        raise FocusChildConflict('Forge receipt changed after reservation')
    return receipt


def _lost_worker(row):
    """Surface a confirmed loss to the ordinary event path, never as a result."""
    import forge
    c = row['continuity']
    if row['status'] != 'waiting' or c['claim'] or c['event'] or c['wait_for'] not in ('forge', 'all'):
        return
    for member in cases.forge_workers(c):
        tid, aid = member['forge_task'], member['forge_agent']
        if not (isinstance(tid, str) and isinstance(aid, str)):
            continue
        view = dict(row, run_ids=[*row['run_ids'], c['source']['run_id']])
        if forge.observe_focus_child(view, tid, aid) != {}:
            continue
        path = forge._unit_dir(tid, 'agents', aid)
        request = forge._read_json(path / 'request.json', {}) or {}
        created = forge._wake_parse_iso(request.get('created') or '')
        if (not created or time.time() - created < forge._SPAWN_GRACE_SEC
                or forge._unit_state(path).get('status') != 'lost'):
            continue

        def block(current):
            if (current['revision'] != row['revision'] or forge._read_json(path / 'request.json') != request
                    or (path / 'result.json').exists() or forge._unit_state(path).get('status') != 'lost'):
                raise ValueError('worker changed')
            current['continuity']['lost_worker'] = member
            current.update(status='blocked', blocker='lost_worker')
        cases.update(row['id'], block)
        return


def _stamp(room, ingress):
    if not isinstance(ingress, str) or not ingress.startswith('note:'):
        return ''
    suffix = '' if room == rooms.ROOM_DEFAULT else '__to__' + re.escape(room)
    match = re.fullmatch(r'note:([0-9]{8}T[0-9]{12}Z)' + suffix, ingress)
    return match[1] if match else ''


def _document(doc, stamp):
    if not isinstance(doc, dict) or not stamp:
        return False
    path, digest, size = doc.get('path'), doc.get('sha256'), doc.get('size')
    return (isinstance(path, str) and path == _ATTACHMENTS + stamp + '/' + Path(path).name
            and Path(path).name not in ('', '..') and ':' not in path and not credential_floor(path)
            and type(size) is int and size >= 0 and isinstance(digest, str)
            and bool(re.fullmatch('[0-9a-f]{64}', digest)))


def _read_path(wid, doc):
    attachment = Path(doc['path']).relative_to(_ATTACHMENTS)
    return (store._dir(wid).relative_to(store.BASE) / 'files' / attachment).as_posix()


def _documents(tree, wid, event, *, prepare=False):
    """The inbox is fenced from fs_read. Expose only the exact observed bytes on the card.

    Render is pure: the copy exists before task_window stores its durable prompt.
    On resume the copy is authoritative, even after inbox retention has expired.
    """
    if not event:
        return True
    stamp = _stamp(event['chat_id'], event['ingress_id'])
    if not stamp or not isinstance(event['documents'], list):
        return False
    try:
        for doc in event['documents']:
            if not _document(doc, stamp):
                return False
            root = Path(tree).resolve(strict=True)
            path = root / _read_path(wid, doc)
            if path.resolve() != path:
                return False
            if prepare and not path.exists():
                source = root / doc['path']
                if source.resolve(strict=True) != source or not source.is_file():
                    return False
                stage, digest, size = run_manager._stage_file_copy(path.parent, source)
                try:
                    if (digest, size) != (doc['sha256'], doc['size']):
                        return False
                    stage.rename(path)
                finally:
                    stage.unlink(missing_ok=True)
            elif (not path.is_file() or path.stat().st_size != doc['size']
                  or run_manager._file_sha256(path) != doc['sha256']):
                return False
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def _inputs(tree, wid, c, *, prepare=False):
    if c['wait_for'] in ('forge', 'all') and c['event']:
        current = store.card(wid, include_body=False)
        if not current or _forge_event(current) != c['event']:
            return False
    message = {} if c['wait_for'] in ('forge', 'all') else c['event']
    return all(event.get('chat_id') == c['source']['chat_id']
               and _documents(tree, wid, event, prepare=prepare)
               for event in (message, c.get('material')) if event)


def _room_open(continuity, room):
    tree = continuity.desks.tree
    return (rooms.is_room(room) and (room == rooms.ROOM_DEFAULT or room in rooms.load(tree))
            and not freeze.blocked(tree, room))


def observe(continuity, room, ingress_id, text, documents):
    """Only the runner's admitted note, never an alarm, file name in prose or Telegram.

    Keep the first qualifying input even while a blocker notice awaits delivery.
    Pausing autonomy stops execution, not the recording of an owner response.
    """
    stamp = _stamp(room, ingress_id)
    if not cases.enabled() or not stamp or not _room_open(continuity, room):
        return
    docs = [{key: doc[key] for key in ('path', 'size', 'sha256')}
            for doc in documents if _document(doc, stamp)]
    omit = credential_floor(text)
    event = dict(chat_id=room, ingress_id=ingress_id, documents=docs, text='' if omit else text)
    if omit:
        event['text_omitted'] = 'credential'

    def accepts(row):
        c = row['continuity']
        armed = (row['status'] == 'waiting' or
                 (row['status'] == 'verifying' and c['report'].get('notice_revision')))
        return (armed and not c['claim'] and not c['event'] and not c.get('timed_return')
                and cases._matches(c, event) and work_origin.verify(c['source']))

    def record(current):
        if not accepts(current):
            raise ValueError('case_wait_changed')
        current['continuity']['event'] = event

    for row in cases.rows(room=room, statuses={'waiting', 'verifying'}):
        try:
            if accepts(row):
                cases.update(row['id'], record)
        except _RECORD_ERRORS:
            log.warning('Case input not recorded [%s]', row['id'], exc_info=True)


@frame_language.pinned
def render(row) -> str:
    """The caller supplies the revision the model will see after attach_run."""
    c = row['continuity']
    facts = {key: c[key] for key in ('next_move', 'reason', 'source', 'wait_for', 'when', 'event',
                                      'last_run', 'report_required', 'time_rule', 'timed_return') if key in c}
    facts.update(work_id=row['id'], revision=row['revision'], goal=row['goal'],
                 report_state=c['report'].get('state') or ('owed' if c['report_required'] else 'none'))
    for field in ('event', 'material'):
        if not c.get(field, {}).get('documents'):
            continue
        documents = [dict(doc, path=_read_path(row['id'], doc), expected_sha256=doc['sha256'])
                     for doc in c[field]['documents']]
        facts[field] = dict(c[field], documents=documents, document_reader='fs_read')
    if c.get('notices'):
        notice = next(reversed(c['notices'].values()))
        facts['blocker_notice'] = {key: notice[key] for key in ('state', 'notice_revision', 'input_ingress_id')
                                   if key in notice}
    guide = frame_language.text('native.cases.return')
    # Protocol 1 also covers the preserved 3.8.1 catalog, where the base
    # guide contains the reporting instructions instead of a separate pair.
    catalog = frame_language.catalog(frame_language.language())
    if 'work.reply.report' in catalog or 'work.reply.no_report' in catalog:
        guide += '\n' + frame_language.text('work.reply.report' if c['report_required'] else 'work.reply.no_report')
    if c['wait_for'] in ('forge', 'all'):
        guide += '\n' + frame_language.text('work.linked.read')
    return guide + '\n' + json.dumps(
        facts, ensure_ascii=False, separators=(',', ':'))


def returns_enabled(continuity, room):
    """The active owner note itself is still pending when reply takes a commitment."""
    return cases.enabled() and not owner_stop.paused() and _room_open(continuity, room)


def _open(continuity, c):
    room = c['source']['chat_id']
    return (returns_enabled(continuity, room) and work_origin.verify(c['source'])
            and not continuity.pending_input(room))


def _due(row, now):
    c = row['continuity']
    if row['status'] not in ('ready', 'waiting') or c['claim'] or c['report'] or row.get('frozen_by_her'):
        return False
    mode = c['wait_for']
    if mode in ('forge', 'all'):
        from core import events
        return events.enabled() and bool(_forge_event(row))
    if mode in ('message', 'document'):
        return cases.input_due(c, bool(cases._matches(c, c['event'])), now)
    return mode == 'ready' or (mode == 'time' and c['when'] <= now)


def _issuers(c):
    return {c.get('armed_by', c['source']['run_id']), *(c[k] for k in ('decided_by', 'edited_by') if k in c)}


def _block_cancelled(snapshot, rid):
    """No run or append was authorized. A later owner decision can re-arm the case."""
    def block(row):
        c = row['continuity']
        if row != snapshot or c['claim']:
            raise ValueError('case_decision_changed')
        if c['report']:
            if c['report']['state'] != 'ready':
                raise ValueError('report_changed')
            # A draft is evidence, not a receipt. Leave the final debt outstanding.
            c.setdefault('withdrawn_reports', {})[str(row['revision'])] = dict(
                c['report'], state='withdrawn', cancelled_run=rid)
            c['report'] = {}
        row.update(status='blocked', blocker='case_run_cancelled', phase='execute')
    cases.update(snapshot['id'], block)


def decision_done(manager, row, *, settle=False):
    """One control policy for a new voice and a new report, never receipt recovery.

    The source remains the address. Only a verified, explicit owner re-arm can
    replace its cancelled instruction; renaming the card cannot do that.
    Settle only from a scan, never from inside a case update.
    """
    c = row['continuity']
    source = c['source']['run_id']
    issuers = _issuers(c)
    held = False
    for rid in issuers | {source}:
        m = manager.manifest(rid)
        ctx = m['context']
        if ctx['run_id'] != rid:
            raise ValueError('case_run_mismatch')
        if rid != source:
            context = run_context.RunContext.from_dict(ctx)
            if ctx.get('work_id'):
                # A clean orphan retry may have attached *after* the last defer.
                previous = row['run_ids']
                if (rid != c.get('decided_by') or rid in (c.get('armed_by'), c.get('edited_by'))
                        or not _mine(ctx, row['id'], rid) or rid not in previous):
                    raise ValueError('case_decision_changed')
                if previous[-1] != rid:
                    if c['report'] or previous[-2] != rid or c.get('last_run', {}).get('run_id') != previous[-1]:
                        raise ValueError('case_decision_changed')
            else:
                cases._admit(context, row, row['id'])
        if m['status'] == 'cancelled' and not m.get('control'):
            if rid not in issuers:
                continue
            if settle:
                _block_cancelled(row, rid)
            return False
        if m.get('control') or m['status'] not in ('done', 'failed'):
            held = True  # pause, pending cancellation, unresolved tools or still executing
    return not held


def _prior_done(manager, row, *, settle=False):
    c = row['continuity']
    if not decision_done(manager, row, settle=settle):
        return False
    # Historical attempts must have stopped, but a superseded cancellation
    # or an evidence-free orphan is not a veto on the current instruction.
    for rid in set(row['run_ids']) - _issuers(c):
        m = manager.manifest(rid)
        if (m['context']['run_id'] != rid or m.get('control')
                or m['status'] not in run_manager.TERMINAL_STATUSES):
            return False
    return True


def _mine(ctx, wid, rid):
    return (ctx['run_id'] == rid and ctx.get('work_id') == wid and not ctx.get('work_alarm_id')
            and ctx['kind'] == 'task_window' and ctx['principal_id'] == 'praxis:self'
            and ctx['scope'] == 'owner' and ctx.get('origin_chat_id') is None
            and ctx.get('delivery_chat_id') is None and ctx['goal'] == 'case:' + wid)


def verify_resume(continuity, context):
    """Recheck this private return before resuming, including after a recorded decision."""
    wid, rid = context.work_id, context.run_id
    row = store.card(wid, include_body=False)
    if (not _mine(context.to_dict(), wid, rid) or not cases._valid(row, wid)
            or rid not in row['run_ids'] or not _open(continuity, row['continuity'])):
        raise ValueError('case_return_unavailable')
    cases.boundary(context)
    c = row['continuity']
    if c['claim'].get('run_id') == rid:
        if (row['revision'] != c['claim']['revision'] + 1 or row['run_ids'][-1] != rid
                or not _inputs(continuity.desks.tree, wid, c)):
            raise ValueError('case_return_changed')
    elif c.get('decided_by') != rid:
        raise ValueError('case_return_superseded')


def _pre_dispatch(manager, rid, m):
    """A full preparation-only journal. Even a possibly billed model call excludes a retry."""
    state = None
    seq = 0
    for seq, entry in enumerate(manager.iter_events(rid, strict=True), 1):
        if entry['seq'] != seq or entry['run_id'] != rid:
            return False
        kind = entry['kind']
        if seq == 1:
            if kind != 'run_created' or entry['status'] != 'pending':
                return False
            state = 'pending'
        elif state in run_manager.TERMINAL_STATUSES:
            if kind not in ('recap_written', 'recap_recovered', 'run_promoted', 'recap_promotion_recovered'):
                return False
        elif kind == 'status_changed' and entry['from_status'] == state:
            state = entry['to_status']
            if state == 'paused' and entry.get('details', {}).get('pause_kind') != 'process_recovery':
                return False
            if state not in ('running', 'paused', 'failed', 'cancelled'):
                return False
            if state == 'cancelled' and (entry.get('control_action') != 'cancel'
                                         or entry.get('requested_by') != 'resume:evidence-free-orphan'):
                return False
        elif not ((kind == 'context_snapshot_degraded' and seq == 2)
                  or (state == 'running' and kind in ('run_checkpoint', 'model_input'))):
            return False
    return (seq == m['event_seq'] and state == m['status'] == m['terminal']['status']
            and manager.status(rid)['terminalizable'])


def _interrupted_open(manager, wid, rid):
    """Under the dispatch lease retire only the exact pre-checkpoint creation prefix."""
    directory = manager.path(rid)
    with manager._locked(directory):
        m = manager._manifest_locked(directory)
        status = m['status']
        if (not _mine(m['context'], wid, rid) or m.get('control') or m['event_seq'] > 4
                or status not in ('pending', 'running', 'paused')):
            return m
        events = manager._read_events(directory, strict=True)
        if (not events or len(events) != m['event_seq'] or events[0]['kind'] != 'run_created'
                or events[0]['status'] != 'pending'
                or any(e['run_id'] != rid or e['seq'] != n for n, e in enumerate(events, 1))):
            return m
        tail = events[2:] if len(events) > 1 and events[1]['kind'] == 'context_snapshot_degraded' else events[1:]
        expected = {'pending': [], 'running': ['running'], 'paused': ['running', 'paused']}[status]
        if (any(e['kind'] != 'status_changed' for e in tail)
                or [e['to_status'] for e in tail] != expected
                or [e['from_status'] for e in tail] != ['pending', 'running'][:len(tail)]
                or (status == 'paused' and tail[-1].get('details', {}).get('pause_kind') != 'process_recovery')):
            return m
        return manager._transition_locked(directory, m, 'failed', expected=status,
                                          reason='case_interrupted_before_checkpoint')


def _recover(manager, row):
    wid, c = row['id'], row['continuity']
    rid = c['claim']['run_id']
    try:
        m = manager.manifest(rid)
    except run_manager.RunNotFound:
        if rid in row['run_ids'] or not manager.creation_absent(rid):
            return row  # an incomplete or previously attached run is not known absent
        status, retry = 'absent', True
    else:
        if not _mine(m['context'], wid, rid):
            raise ValueError('case_run_mismatch')
        if m['status'] in ('pending', 'running', 'paused') and m['event_seq'] <= 4:
            m = _interrupted_open(manager, wid, rid)
        status = m['status']
        if status not in run_manager.TERMINAL_STATUSES:
            return row  # manual pause, checkpoint, blocked and in_doubt stay attached
        retry = (status in ('failed', 'cancelled') and not c.get('last_run')
                 and _pre_dispatch(manager, rid, m))

    def settle(current):
        state = current['continuity']
        if current['revision'] != row['revision'] or state['claim'] != c['claim']:
            raise ValueError('case_decision_changed')
        state['claim'] = {}
        if status != 'absent':
            state['last_run'] = dict(run_id=rid, status=status)
        if retry:
            current['status'] = 'ready' if state['wait_for'] == 'ready' else 'waiting'
        else:
            current.update(status='blocked', blocker='case_without_decision')

    return cases.update(wid, settle)


def _activate(continuity, row):
    agent, wid, rid = continuity.agent, row['id'], run_context.new_run_id()
    manager = agent._runs()
    claim = dict(run_id=rid, revision=row['revision'] + 1)

    def reserve(current):
        c, now = current['continuity'], time.time()
        if (current['revision'] != row['revision'] or not _due(current, now)
                or not _prior_done(manager, current) or not _open(continuity, c)):
            raise ValueError('case_wait_changed')
        if c['wait_for'] in ('forge', 'all'):
            c['event'] = _forge_event(current)
            if not c['event']:
                raise ValueError('forge_wait_changed')
        if not _inputs(continuity.desks.tree, wid, c, prepare=True):
            current.update(status='blocked', blocker='case_document_changed')
            return
        if 'time_rule' in c and not c.get('timed_return'):
            c['timed_return'] = dict(as_of=now, elapsed=c['when'] <= now, received=bool(c['event']))
        c['claim'] = claim
        current['status'] = 'running'

    def before(context):
        # The adapter calls this inside owner_stop.LOCK. No SQLite waits,
        # attachment hashing or run-store locks here; full checks bracket creation.
        current = store.card(wid, include_body=False)
        if (not _mine(context.to_dict(), wid, rid) or current != reserved
                or not cases.enabled() or current['continuity']['source']['owner_stamp'] != continuity.owner_stamp()):
            raise ValueError('case_reservation_changed')

    def opened(actual):
        current = store.card(wid, include_body=False)
        manifest = manager.manifest(rid)
        if (actual != rid or not _mine(manifest['context'], wid, rid) or manifest['status'] != 'running'
                or (manifest.get('control') or {}).get('action') or current['status'] != 'running'
                or current['revision'] != claim['revision'] + 1 or current['continuity']['claim'] != claim
                or current['run_ids'] != [*row['run_ids'], rid]
                or not _inputs(continuity.desks.tree, wid, current['continuity'])
                or not _open(continuity, current['continuity'])):
            raise ValueError('case_handoff_changed')
        state = current['continuity']
        if state['wait_for'] in ('forge', 'all'):
            import forge
            from core import events, subagents
            members = [(m['forge_task'], m['forge_agent']) for m in cases.forge_workers(state)]
            if not events.mark_delivered_if([subagents.event_key(*m) for m in members], events.enabled):
                raise ValueError('forge_events_disabled')
            forge.mark_seen([':'.join(m) for m in members])

    reserved = cases.update(wid, reserve)
    if reserved['continuity']['claim'] != claim:
        return False
    try:
        bot = continuity.telegram() if continuity.telegram else None
        with continuity.activation(before) as activation:
            agent.task_window('case:' + wid, assigned_run_id=rid, work_id=wid, on_run=opened,
                              transport='connected' if bot is not None and bot.connected() else 'disconnected')
            return activation['run_id'] == rid
    finally:
        current = store.card(wid, include_body=False)
        if current and current['continuity']['claim'] == claim:
            _recover(manager, current)


def tick(continuity) -> bool:
    """At most one private return; unresolved claims do not starve independent cases."""
    if (not cases.enabled() or owner_stop.paused() or not store._root().is_dir()
            or not continuity.agent.llm.configured()):
        return False
    with (store._root() / '.continuity-dispatch').open('a+b') as guard:
        if not run_manager._try_advisory_lock(guard.fileno()):
            return False
        manager = continuity.agent._runs()
        rows = cases.rows(statuses={'ready', 'running', 'waiting'})
        for row in sorted(rows, key=lambda r: str(r.get('updated_at') or '')):
            try:
                if row['continuity']['claim']:
                    row = _recover(manager, row)
                if row['status'] not in ('ready', 'waiting'):
                    continue
                import forge
                try:
                    due = _due(row, time.time())
                except forge.FocusChildConflict:
                    def reconcile(current):
                        if current['revision'] == row['revision']:
                            try:
                                _forge_event(current)
                            except forge.FocusChildConflict:
                                current['continuity']['forge_conflict'] = True
                                current.update(status='blocked', blocker='forge_conflict')
                                return
                        raise ValueError('forge_wait_changed')
                    cases.update(row['id'], reconcile)
                    continue
                if not due:
                    _lost_worker(row)
                    # Surface cancelled waits even before the deadline/input.
                    # No run lock or WAL scan per idle wait unless a published
                    # cancellation needs confirmation. Never authorize this way.
                    if any(run_manager._read_json(manager.path(rid) / 'manifest.json')['status'] == 'cancelled'
                           for rid in _issuers(row['continuity'])):
                        decision_done(manager, row, settle=True)
                    continue
                if not (_open(continuity, row['continuity']) and _prior_done(manager, row, settle=True)):
                    continue
            except _RECORD_ERRORS:
                log.warning('Unresolved case retained [%s]', row['id'], exc_info=True)
                continue
            try:
                return _activate(continuity, row)
            except _RECORD_ERRORS:
                log.warning('Case handoff interrupted [%s]', row['id'], exc_info=True)
                return False
    return False
