"""Admit at most one private desk window in the runner's idle slot.

The dispatch lease spans claim -> durable run -> on_run -> return. The card
lock never spans execution. After on_run only the *same* durable run may
resume. Even a clean end_turn is not a decision about the card.
"""
from __future__ import annotations

import logging
import time

import owner_stop
import run_context
import run_manager
import work_desk as desk
import work_store
from localharness import case_dispatch

log = logging.getLogger('helene.desk_dispatch')
_RECORD_ERRORS = (OSError, ValueError, KeyError, TypeError, run_manager.RunError, work_store.WorkConflict)


def _mine(context, wid, rid):
    return (desk.private(context) and context.run_id == rid and context.work_id == wid
            and context.goal == 'case:' + wid)


def _manifest(manager, wid, rid):
    m = manager.manifest(rid)
    ctx = run_context.RunContext.from_dict(m['context'])
    if not _mine(ctx, wid, rid):
        raise ValueError('desk_run_mismatch')
    return m


def verify_resume(continuity, context):
    """Recheck authority, not the scheduler. A new note cannot revoke end_turn.

    The runner gates entry into resume on desk_ready. This check is also
    invoked *inside* continued execution, including after a card decision.
    """
    wid, rid = context.work_id, context.run_id
    if (owner_stop.paused() or not desk.is_desk(wid) or not _mine(context, wid, rid)
            or not desk.authorized(wid, rid)):
        raise ValueError('desk_return_unavailable')
    row = desk.card(wid)
    claim = row['continuity']['claim']
    if (row['run_ids'][-1:] != [rid] or not (
            (claim.get('run_id') == rid and claim.get('opened') is True
             and row['revision'] == claim['revision'])
            or (not claim and desk.decided(wid, rid)))):
        raise ValueError('desk_return_superseded')


def _settled(m):
    # A stale-guard cancellation is explicitly reversible by authorize_resume.
    # Do not revoke its claim or let a later edit start a competing window.
    return (not m.get('control') and m['status'] in run_manager.TERMINAL_STATUSES
            and m['terminal']['status'] == m['status']
            and (m.get('resume_stale_guard') or {}).get('phase') != 'closed')


def _prior_done(manager, row):
    """A rename cannot unpause the window which set the time, or undo a cancel."""
    c = row['continuity']
    for rid in desk.decision_runs(row):
        if rid in row['run_ids']:
            m = _manifest(manager, row['id'], rid)
        else:
            m = manager.manifest(rid)
            ctx = run_context.RunContext.from_dict(m['context'])
            if ctx.run_id != rid or ctx.work_id or not desk.private(ctx):
                raise ValueError('desk_origin_mismatch')
        if not _settled(m):
            return False
        if m['status'] == 'cancelled' and rid in (c['wait_by'], c['decided_by']):
            desk.block(row['id'], rid, 'desk_run_cancelled', revision=row['revision'])
            return False
    return True


def _recover(manager, row):
    wid, claim = row['id'], row['continuity']['claim']
    rid = claim['run_id']
    try:
        m = _manifest(manager, wid, rid)
    except run_manager.RunNotFound:
        # A partial create (including an empty directory) or a vanished run
        # which had already opened is not proof that no action happened.
        if not claim.get('opened') and manager.creation_absent(rid):
            return desk.release(wid, rid)
        return row
    if m['status'] in ('pending', 'running', 'paused') and m['event_seq'] <= 4:
        # This helper checks the exact run_created/status WAL prefix under
        # the run lock. It leaves manual pauses and checkpoints untouched.
        m = case_dispatch._interrupted_open(manager, wid, rid)
    if not _settled(m):
        return row
    if (not claim.get('opened') and m['status'] in ('failed', 'cancelled')
            and case_dispatch._pre_dispatch(manager, rid, m)):
        return desk.release(wid, rid, interrupted=True)
    return desk.block(wid, rid, 'desk_without_decision')


def _ready(continuity):
    return (not owner_stop.paused() and continuity.desk_ready()
            and continuity.agent.llm.configured())


def _activate(continuity, manager, row):
    wid, rid = row['id'], run_context.new_run_id()
    reserved = desk.claim(wid, row['revision'], rid, time.time())

    def before(context):
        # Called inside owner_stop.LOCK by Continuity.install. Do not take
        # another lock here or perform an inbox scan under the stop lock.
        if not _mine(context, wid, rid) or desk.card(wid) != reserved:
            raise ValueError('desk_reservation_changed')

    def opened(actual):
        m = _manifest(manager, wid, rid)
        if (actual != rid or m['status'] != 'running' or m.get('control')
                or not _ready(continuity)):
            raise ValueError('desk_handoff_changed')
        desk.opened(wid, rid)

    try:
        if not _ready(continuity):
            return False
        bot = continuity.telegram() if continuity.telegram else None
        transport = 'connected' if bot is not None and bot.connected() else 'disconnected'
        with continuity.activation(before) as activation:
            continuity.agent.task_window('case:' + wid, assigned_run_id=rid, work_id=wid,
                                         on_run=opened, transport=transport)
            return activation['run_id'] == rid
    finally:
        current = desk.card(wid)
        if current['continuity']['claim'].get('run_id') == rid:
            _recover(manager, current)


def tick(continuity) -> bool:
    """True denotes a handoff, never a successful outcome. Busy belongs to the runner."""
    root = desk._root()
    if root != continuity.desks.tree / 'memory/.desk':
        return False
    if not root.is_dir() or not _ready(continuity):
        return False
    with (root / '.dispatch').open('a+b') as guard:
        if not run_manager._try_advisory_lock(guard.fileno()):
            return False
        manager = continuity.agent._runs()
        for row in sorted(desk.rows(), key=lambda item: item['updated_at']):
            try:
                if row['continuity']['claim']:
                    row = _recover(manager, row)
                c = row['continuity']
                if (row['status'] not in ('ready', 'waiting') or c['claim']
                        or not (c['wait_for'] == 'ready' or
                                (c['wait_for'] == 'time' and c['when'] <= time.time()))
                        or not _prior_done(manager, row)):
                    continue
            except _RECORD_ERRORS:
                log.warning('Unconfirmed private window retained')
                continue
            try:
                return _activate(continuity, manager, row) if _ready(continuity) else False
            except (*_RECORD_ERRORS, continuity.agent.DurableExecutionError):
                log.warning('Private window handoff interrupted')
                return False
    return False
