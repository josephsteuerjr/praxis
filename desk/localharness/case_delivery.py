"""Project ordinary case reports into their originating local window only.

The window archive is the receipt, not a second network outbox. Its writer lock
precedes the case lock. Only the writer's pre-append callback can mark a draft
unknown. Withdrawal and answering a notice can beat that claim, but cannot
retroactively withdraw a message already visible in the window.
"""
from __future__ import annotations

import logging
import sqlite3

from deskd import freeze, rooms
from localharness.case_dispatch import decision_done
import owner_stop
import run_manager
import transport
import work_cases as cases
import work_origin
import work_store as store
from work_delivery import validate_text

log = logging.getLogger('helene.case_delivery')


def _key(row):
    c = row['continuity']
    report = c['report']
    if (row['kind'] != 'continuity' or row['status'] != 'verifying' or row['phase'] != 'deliver'
            or c['report_required'] is not True or c['claim'] or 'receipt' in report
            or report['state'] not in ('ready', 'unknown')):
        raise ValueError('invalid_report')
    validate_text(report['text'])
    key = 'continuity-report:' + row['id']
    if 'notice_revision' in report:
        revision = report['notice_revision']
        if type(revision) is not int or not 0 < revision <= row['revision']:
            raise ValueError('invalid_notice_revision')
        key += f':notice:{revision}'
        if key in c.get('notices', {}):
            raise ValueError('notice_already_settled')
    return key


def _file_notice(row, key):
    c = row['continuity']
    c.setdefault('notices', {})[key] = c['report']
    c['report'] = {}
    row.update(status='ready' if c['wait_for'] == 'ready' else 'waiting', phase='execute')


def _suppress(snapshot, key):
    def suppress(row):
        c = row['continuity']
        if row != snapshot or not cases._matches(c, c['event']):
            raise ValueError('notice_changed')
        c['report'].update(state='not_sent', input_ingress_id=c['event']['ingress_id'])
        _file_notice(row, key)
    cases.update(snapshot['id'], suppress)


def _admit(adapter, row, *, settle=False):
    c = row['continuity']
    source = c['source']
    room = source['chat_id']
    if not work_origin.verify(source) or row.get('frozen_by_her'):
        raise ValueError('case_authority')
    if not c.get('decided_by') or not decision_done(adapter.agent._runs(), row, settle=settle):
        raise ValueError('case_run_held')
    if (not cases.enabled() or freeze.blocked(adapter.desks.tree, room)
            or (room != rooms.ROOM_DEFAULT and room not in rooms.load(adapter.desks.tree))
            or adapter.pending_input(room) or owner_stop.paused()):
        raise ValueError('case_delivery_held')


def _reset(snapshot):
    """Only before any write, under the archive lock. Preserve a late event."""
    def reset(row):
        report = row['continuity']['report']
        if report != snapshot['continuity']['report'] or _key(row) != _key(snapshot):
            raise ValueError('report_changed')
        report.pop('delivery_key')
        report.pop('archive_before')
        report['state'] = 'ready'
    return cases.update(snapshot['id'], reset)


def _one(adapter, row):
    key = _key(row)
    c = row['continuity']
    source = c['source']
    room = source['chat_id']
    if (not transport.is_room(room) or adapter.desks.tree.resolve() != store.BASE.resolve()
            or not work_origin.verify(source)):
        raise ValueError('case_origin')
    desk = adapter.desks.get(room)
    if desk.stream != room or desk.tree != adapter.desks.tree:
        raise ValueError('case_destination')
    archive = rooms.archive_path(desk.tree, room)
    report = c['report']
    if report['state'] == 'unknown':
        marker = report.get('archive_before')
        if (report.get('delivery_key') != key or not isinstance(marker, list) or len(marker) != 5
                or not all(type(field) is int for field in marker)):
            raise ValueError('invalid_report_attempt')
        # Restart in the gap between persisting the marker and appending: an
        # unchanged file generation under the same writer lock proves no write.
        # Never infer absence from a missing, replaced or damaged archive.
        with transport._path_lock(archive):
            if transport._report_generation(archive) == tuple(marker):
                row = _reset(row)
                c, report = row['continuity'], row['continuity']['report']
    reconcile = report['state'] == 'unknown'
    if not reconcile:
        if 'delivery_key' in report or 'archive_before' in report:
            raise ValueError('unexpected_report_attempt')
        _admit(adapter, row, settle=True)
        if 'notice_revision' in report and c['event']:
            _suppress(row, key)
            return 0

    attempt = row if reconcile else None

    def authorize():
        nonlocal attempt

        def claim(current):
            if current != row:
                raise ValueError('report_changed')
            _admit(adapter, current)
            current['continuity']['report'].update(state='unknown', delivery_key=key,
                archive_before=list(transport._report_generation(archive)))

        attempt = cases.update(row['id'], claim)
        # The card write may have blocked. Check again at the actual write,
        # while this stack still knows no bytes have gone to the archive.
        try:
            if store.card(row['id'], include_body=False) != attempt:
                raise ValueError('report_changed')
            _admit(adapter, attempt)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            _reset(attempt)
            raise

    observed = []
    mid = desk.deliver_once(report['text'], key=key, strict_archive=True,
                            reconcile_only=reconcile, authorize=authorize, on_report_generation=observed.append)
    if not attempt or mid != transport.Desk.delivery_id(key):
        raise ValueError('invalid_report_receipt')

    def accept(current):
        state = current['continuity']
        draft = state['report']
        if (state['source'] != source or draft != attempt['continuity']['report']
                or _key(current) != key or draft['state'] != 'unknown'):
            raise ValueError('report_changed')
        # Reconciliation itself can outlast a profile change. Leave the
        # immutable archive entry alone; only its owner can accept the receipt.
        if not work_origin.verify(source):
            raise ValueError('case_origin')
        if observed != [transport._report_generation(archive)]:
            raise ValueError('report_archive_changed')
        draft.pop('archive_before')
        draft.update(state='accepted', receipt=dict(message_id=mid, delivery_key=key, chat_id=room))
        if 'notice_revision' in draft:
            _file_notice(current, key)
        else:
            current.update(status='done', phase='deliver')

    with transport._path_lock(archive):
        cases.update(row['id'], accept)
    return 1


def tick(continuity) -> int:
    """Count confirmed reports, including recovered receipts; isolate held cards."""
    if not cases.enabled() or not store._root().is_dir():
        return 0
    accepted = 0
    # The transport lock is in-process. A second runner opening the same tree
    # must not recover an attempt while the first can still append its bytes.
    with (store._root() / '.continuity-delivery').open('a+b') as guard:
        if not run_manager._try_advisory_lock(guard.fileno()):
            return 0
        for row in cases.rows(statuses={'verifying'}):
            if row.get('status') != 'verifying' or not row['continuity'].get('report'):
                continue
            try:
                accepted += _one(continuity, row)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
                log.warning('Case report held [%s] (%s)', row.get('id'), type(exc).__name__)
    return accepted
