"""One archive receipt per linked decision. No network or guessing by text.

A claim must have settled and the deciding run must have closed successfully.
Hold the card through the final window write. A persisted unknown can only
reconcile its existing archive entry or prove no change under the writer lock.
"""
from __future__ import annotations

import logging
import sqlite3

from deskd import freeze, rooms
import owner_stop
import run_manager
import transport
import work_closing
from work_delivery import admit_author, check_resets
import work_lifecycle as work
import work_origin
import work_reporting as report
import work_return

log = logging.getLogger('helene.linked_delivery')
_HELD = (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError,
         StopIteration, RuntimeError, run_manager.RunError, sqlite3.Error)


def _admit(adapter, row, *, final=False):
    base = adapter.desks.tree
    manager = adapter.agent._runs()
    draft = row['report']
    source = draft['promise']['source']
    room = source['chat_id']
    revision = draft['decision_revision']
    entry = row['history'][revision - 1]
    rid = entry['origin']['run_id']
    if (row['phase'] != 'reporting' or row['claim'] or not work_origin.verify(source)
            or not work_return._allow(base, row, manager) or not transport.is_room(room)
            or manager.manifest(row['source_run'])['status'] != 'done'
            or work._verified(work.task(base, row['root_id'])).get('promise') != draft['promise']):
        raise ValueError('linked_report_held')
    manifest = manager.manifest(rid)
    if manifest['status'] != 'done' or manifest.get('control') or manifest['context']['run_id'] != rid:
        raise ValueError('linked_decision_held')
    journal = work_return._terminal_evidence(manager, {'run_id': rid}, manifest)
    work_closing._decision_result(manager, row, entry, journal)
    if not any(event['kind'] == 'tool_started' and event.get('call_id') == entry['origin']['call_id']
               and event['args']['work'].get('report_text') == draft['text'] for event in journal):
        raise ValueError('linked_text_changed')
    if not report.current_decision(row, entry):
        raise ValueError('linked_decision_changed')
    authors = report.prior_authors(base, row, manager, revision - 1, entry['results'],
        independent=rid != row['source_run'] and not work_closing.linked(manager.context(rid)))
    authors.add(row['source_run'])
    for key in entry['results']:
        if (not work_return.presentation_valid(manager, row, key)
                or work_return._source_state(base, row, key) is not True):
            raise ValueError('linked_evidence_changed')
    if entry.get('personal_proofs'):
        import work_observations
        if not work_observations.recheck(base, row, manager, entry):
            raise ValueError('linked_observation_changed')
    # Journal and source checks may take time. Check the live window last.
    if (not work.enabled() or adapter.owner_stamp() != source['owner_stamp']
            or freeze.blocked(base, room) or (room != rooms.ROOM_DEFAULT and room not in rooms.load(base))
            or owner_stop.paused() or owner_stop.stopped() or adapter.pending_input(room)):
        raise ValueError('linked_report_held')
    if final:
        admit_author(manager, rid, ('done',), related=authors)
    else:
        check_resets(manager, authors | {rid})


def _one(adapter, root, snapshot):
    base = adapter.desks.tree
    source = snapshot['report']['promise']['source']
    room = source['chat_id']
    if not transport.is_room(room) or not work_origin.verify(source):
        raise ValueError('linked_source_changed')
    desk = adapter.desks.get(room)
    if desk.tree != base or desk.stream != room or base.resolve() != work.work_store.BASE.resolve():
        raise ValueError('linked_destination_changed')
    archive = rooms.archive_path(base, room)
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        if snapshot != row or not work.enabled():
            raise ValueError('linked_decision_changed')
        draft = row['report']
        key = report.key(row)
        state = draft['delivery']
        reconcile = state['state'] == 'unknown'
        if reconcile:
            marker = state['archive_before']
            if (not isinstance(marker, list) or len(marker) != 5 or not all(type(field) is int for field in marker)
                    or 'receipt' in state):
                raise ValueError('invalid_linked_attempt')
            with transport._path_lock(archive):
                if transport._report_generation(archive) == tuple(marker):
                    draft['delivery'] = state = {'state': 'ready'}
                    work._save(base, row, 'report')
                    reconcile = False
        if not reconcile:
            _admit(adapter, row)

        def authorize():
            state.update(state='unknown', archive_before=list(transport._report_generation(archive)))
            work._save(base, row, 'report')
            try:
                _admit(adapter, row, final=True)
            except _HELD:
                # Still under both locks, before the archive writer has received
                # permission to append. A subsequent incoming note may change
                # the archive generation, so record this known non-send now.
                draft['delivery'] = {'state': 'ready'}
                work._save(base, row, 'report')
                raise

        observed = []
        mid = desk.deliver_once(draft['text'], key=key, authorize=authorize,
                                reconcile_only=reconcile, strict_archive=True, on_report_generation=observed.append)
        with transport._path_lock(archive):
            if (state['state'] != 'unknown' or mid != transport.Desk.delivery_id(key)
                    or not work_origin.verify(source) or observed != [transport._report_generation(archive)]):
                raise ValueError('linked_receipt_changed')
            receipt = dict(message_id=mid, delivery_key=key, chat_id=room)
            draft['delivery'] = dict(state='accepted', receipt=receipt)
            if row['author_phase'] == 'blocked':
                row['report'] = report.initial(draft['promise'])
            work._save(base, row, 'report', report_receipt=receipt, decision_revision=draft['decision_revision'])
        return 1


def tick(adapter):
    if not work.enabled():
        return 0
    accepted = 0
    base = adapter.desks.tree
    for root in work.roots(base):
        try:
            row = work.read(base, root)
            if row and row['phase'] == 'reporting' and not row['claim']:
                accepted += _one(adapter, root, row)
        except _HELD as exc:
            log.warning('Linked report held [%s] (%s)', root, type(exc).__name__)
    return accepted
