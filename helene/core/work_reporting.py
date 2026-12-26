"""A linked decision can owe one exact report to its original owner window.

Only the decision transaction creates a draft. The desk, after the deciding
turn closes, owns the archive receipt. Neither a wake nor an ordinary reply
proves delivery, and a blocker notice never discharges the final promise.
"""
from __future__ import annotations

import work_lifecycle as work
import work_origin
from work_delivery import validate_text
from work_lifecycle import _check


def promise(ctx, channel, address, origin):
    _check(address['channel'] == 'window' and not address['messages'] and not address['reply_to']
           and channel.owner and channel.is_dm and ctx.context_snapshot, 'window_required')
    try:
        source = work_origin.source(ctx)
    except ValueError as exc:
        raise work.Conflict('window_changed') from exc
    _check(source['run_id'] == origin['run_id'] and source['chat_id'] == address['chat']
           == address['delivery_chat'], 'window_changed')
    return dict(schema='helene.linked-report.v1', source=source, call_key=origin['call_key'])


def initial(p):
    return dict(promise=p, decision_revision=None, delivery={'state': 'owed'})


def pending(row):
    return (row.get('report') or {}).get('delivery', {}).get('state') in ('owed', 'ready', 'unknown')


def require_release(row, manager=None):
    report = row.get('report')
    if report:
        _check(work_origin.verify(report['promise']['source']), 'window_changed')
        _check(not report['decision_revision'] or not pending(row), 'report_pending')


def key(row):
    report = row['report']
    return 'forge-report:' + work.digest([row['root_id'], row['start_seal'], report['promise'],
                                          report['decision_revision'], report['text']])


def current_decision(row, entry):
    """The pump can still record a paused worker's result before the desk writes.

    Permit bookkeeping, never another decision, a new run or a withdrawal of
    cited evidence. The desk separately reopens the deciding run and sources.
    """
    if row['author_phase'] != work.CHOICES[entry['action']] or row.get('reconciliation'):
        return False
    for event in row['history'][entry['revision']:]:
        action = event['action']
        if action in ('report', 'republication', 'poll', 'poll_shown', 'poll_input',
                      'verified_legacy_review', 'barrier_recheck'):
            continue
        if action == 'result' and event['muted'] and not event['conflict'] and not event['resumed']:
            continue
        if action == 'quiet' and event['result'] not in entry['results']:
            continue
        if action == 'run_done' and event['claim']['run_id'] == entry['origin']['run_id']:
            continue
        return False
    return all(not row['results'][k].get('superseded') and
               row['results'][k]['decision'] == entry['origin']['call_key'] for k in entry['results'])


def decision(row, choice, origin, base, ctx, manager):
    _check('report_required' not in choice, 'report_choice_at_accept_only')
    report = row.get('report')
    action = choice['action']
    if not report or action not in ('block', 'finish', 'drop'):
        _check('report_text' not in choice, 'unexpected_report')
        return {}
    _check(report['delivery']['state'] == 'owed' and not row.get('reconciliation'), 'report_pending')
    proof = work._verified(work.task(base, row['root_id']))
    _check(proof.get('promise') == report['promise'] and proof['seal'] == row['start_seal'], 'window_changed')
    claim = row['claim'] or {}
    _check((not claim or (claim['run_id'] == ctx.run_id and claim.get('close_only')))
           and (ctx.run_id == row['source_run'] or (ctx.scope == 'owner' and ctx.principal_id == 'praxis:self'
                and not ctx.work_id and ctx.origin_chat_id is None and ctx.delivery_chat_id is None)),
           'report_decider_changed')
    text = choice.get('report_text')
    try:
        validate_text(text)
    except (TypeError, ValueError) as exc:
        raise work.Conflict('report_text') from exc
    report.update(text=text, decision_revision=row['revision'] + 1, delivery={'state': 'ready'})
    return dict(report_required=True, report_kind='blocker' if action == 'block' else 'final',
                final_report_due=action == 'block', report_key=key(row))


def validate(row):
    report = row.get('report')
    if not report:
        _check(row.get('reporting_choice') is not True, 'missing_report')
        return
    p = report['promise']
    source = p['source']
    _check(row.get('reporting_choice') is True and p['schema'] == 'helene.linked-report.v1'
           and p['call_key'] == row['history'][0]['origin']['call_key']
           and source['run_id'] == row['source_run'] and row['address']['channel'] == 'window'
           and source['chat_id'] == row['address']['chat'] == row['address']['delivery_chat']
           and next((e['report_snapshot'] for e in reversed(row['history']) if 'report_snapshot' in e), None) == report,
           'invalid_report')
    rev, delivery = report['decision_revision'], report['delivery']
    if rev is None:
        _check(report == initial(p) and row['author_phase'] not in work.CLOSED, 'invalid_promise')
        return
    _check(type(rev) is int and 0 < rev <= row['revision'], 'invalid_report_revision')
    entry = row['history'][rev - 1]
    _check(entry['action'] in ('block', 'drop', 'finish') and entry['report_required'] is True
           and entry['revision'] == rev and work._authored(row, entry, 'coding_session')
           and entry['report_key'] == key(row) == row['calls'][entry['origin']['call_key']]['receipt']['report_key']
           and entry['report_snapshot']['text'] == report['text']
           and delivery['state'] in ('ready', 'unknown', 'accepted'), 'report_changed')
    validate_text(report['text'])
    if delivery['state'] == 'accepted':
        receipt = delivery['receipt']
        _check(receipt['chat_id'] == source['chat_id'] and receipt['delivery_key'] == key(row)
               and receipt['message_id'] and entry['action'] != 'block', 'invalid_receipt')
