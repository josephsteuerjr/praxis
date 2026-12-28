"""A linked decision can owe one exact report to its original owner window.

Only the decision transaction creates a draft. The desk, after the deciding
turn closes, owns the archive receipt. Neither a wake nor an ordinary reply
proves delivery, and a blocker notice never discharges the final promise.
"""
from __future__ import annotations

import frame_language
import work_lifecycle as work
import work_origin
from work_delivery import check_resets, validate_text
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


def state(row):
    return (row.get('report') or {}).get('delivery', {}).get('state', '')


def pending(row):
    return state(row) in ('owed', 'ready', 'unknown')


def _pause_context(ctx):
    """Independent private windows and self alarms, never another linked return."""
    import work_closing
    return (getattr(ctx, 'kind', '') in ('task_window', 'wake') and ctx.scope == 'owner'
            and ctx.principal_id == 'praxis:self' and not ctx.work_id and not work_closing.linked(ctx)
            and not ctx.origin_chat_id and not ctx.delivery_chat_id and not ctx.origin_message_ids)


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
    import work_closing
    private = (ctx.scope == 'owner' and ctx.principal_id == 'praxis:self' and not ctx.work_id
               and ctx.origin_chat_id is None and ctx.delivery_chat_id is None)
    if claim:
        _check(private and claim['run_id'] == ctx.run_id and claim.get('close_only'), 'report_decider_changed')
    else:
        _check(ctx.run_id == row['source_run'] or (private and not work_closing.linked(ctx)), 'report_decider_changed')
    text = choice.get('report_text')
    try:
        validate_text(text)
    except (TypeError, ValueError) as exc:
        raise work.Conflict('report_text') from exc
    try:
        prior_authors(base, row, manager, row['revision'], choice.get('results', []),
                      current=ctx.run_id, independent=not claim and ctx.run_id != row['source_run'])
    except (OSError, KeyError, ValueError, TypeError, IndexError, AttributeError, RuntimeError) as exc:
        # A local proof refusal must not itself become an uncertain tool effect.
        raise work.Conflict(frame_language.text('work.linked.report_evidence')) from exc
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


def _report_journal(manager, events):
    """Check each participating private window, including a separate repair author."""
    import agent
    import work_return
    rid = events[0]["run_id"]
    channel, _ = agent._load_exact_run_channel(manager, manager.context(rid))
    _check(channel.praxis_self and not channel.owner
           and channel.chat_id is None, "not an independent private window")
    work_return._calls(manager, rid)
    _check_tool_outcomes(manager, events)
    _check(not any(e["kind"] == "hand_requested" for e in events), "unconfirmed result in report evidence")
    answered = {e["call_id"] for e in events if e["kind"] == "model_output"}
    unanswered = [e for e in events if e["kind"].startswith("model_")
                  and e.get("call_id") not in answered]
    _check(work_return._no_dispatch(unanswered), "unconfirmed report model invocation")


def _check_tool_outcomes(manager, events):
    status = manager.status(events[0]["run_id"])
    _check(not status["unknown_result_call_ids"] and not status["conflicting_start_call_ids"]
           and not any(e["kind"] == "tool_uncertain_error" or
                       (e["kind"] == "tool_result" and (e.get("metadata") or {}).get("outcome") == "in_doubt")
                       for e in events), "unconfirmed result in report evidence")


def _private_evidence(manager, rid, current):
    import work_return
    manifest = manager.manifest(rid)
    ctx = manager.context(rid)
    _check(_pause_context(ctx) and not (manifest.get("control") or {}).get("action")
           and manifest["status"] == ("running" if rid == current else "done"),
           "private decision evidence not released")
    journal = (work_return._complete_journal(manager, rid, manifest) if rid == current else
               work_return._terminal_evidence(manager, {"run_id": rid}, manifest))
    _report_journal(manager, journal)
    return journal


def _reconciled_release(base, row, manager, entry, active_id):
    """Use the original presentation, never the cancelled turn as a decision.

    Revalidate the two independent receipts (failed diagnostic and work
    reconciliation) on every use, including immediately before delivery.
    """
    import work_bridge
    import work_closing as closing
    import work_receipts
    import work_return
    claim = entry['problem']['reconciled_run']
    rid = claim['run_id']
    _check(work._authored(row, entry, 'coding_session') and
           row['calls'][entry['origin']['call_key']]['receipt'].get('problem') == entry['problem'] and
           claim.get('created') and claim.get('proof') and claim.get('presented') == claim['keys'] and
           not claim.get('stop_requested') and not claim.get('close_only') and
           work_return._presenting_claim(row, rid) == claim, 'unverified reconciled return')
    evidence = _private_evidence(manager, entry['origin']['run_id'], active_id)
    closing._decision_result(manager, row, entry, evidence)
    _, manifest = work_return._matching(manager, row['root_id'], claim, row)
    _check(manifest and manifest['status'] == 'cancelled' and not manifest.get('control'),
           'reconciled return still active')
    journal = work_return._terminal_evidence(manager, claim, manifest)
    errors = [e for e in journal if e['kind'] == 'tool_uncertain_error']
    fixes = [e for e in journal if e['kind'] == 'tool_reconciled']
    changes = [e for e in journal if e['kind'] == 'status_changed']
    _check(len(errors) == len(fixes) == 1 and len(changes) >= 3, 'ambiguous failed read')
    error, fix = errors[0], fixes[0]
    failed, paused, closed = changes[-3:]
    cid = error['call_id']
    starts = closing._events(journal, 'tool_started', cid)
    _check(len(starts) == 1 and [e for e in journal if e['kind'] in work.run_manager.TOOL_OUTCOME_KINDS
                                 and e.get('call_id') == cid] == [fix], 'ambiguous tool resolution')
    start = starts[0]
    args = start['args']
    output = next((e for e in reversed(journal) if e['kind'] == 'model_output' and e['seq'] < start['seq']), None)
    _check(output, 'missing diagnostic request')
    # A user can pause an already paused run. Closing it clears manifest.control
    # without a status transition for that pause. Never borrow this presentation
    # after another intervention, even if the final close was ours.
    controls = [e for e in journal if e['seq'] > output['seq'] and
                (e['kind'] == 'control_requested' or e.get('control_action'))]
    _check(controls == [paused, closed], 'independent control on interrupted return')
    _, answer = closing._pair(manager, rid, output, journal)
    _check(start['tool'] == fix['tool'] == 'coding_agent' and args.get('action') == 'poll' and
           args.get('task_id') == row['root_id'] and work_bridge.direct_block(answer, cid, 'coding_agent', args)
           and work_receipts.lookup(base, row['root_id'], args.get('agent_id'))['reason'] == 'nested_unit'
           and start['seq'] < error['seq'] < failed['seq'] < fix['seq'] < paused['seq'] < closed['seq']
           and fix.get('side_effect') == start.get('side_effect') and fix.get('evidence')
           and fix.get('idempotency_key') == start.get('idempotency_key', '') and fix['outcome'] == 'failed'
           and failed['to_status'] == paused['from_status'] == 'in_doubt'
           and failed.get('details') == dict(call_id=cid, tool='coding_agent')
           and paused['to_status'] == closed['from_status'] == 'paused'
           and paused.get('control_action') == 'resolve_in_doubt' and closed.get('control_action') == 'cancel'
           and paused.get('details') == dict(resolved_call_id=cid, outcome='failed')
           and fix.get('resolved_by') == paused.get('requested_by') == closed.get('requested_by') == 'praxis:self',
           'expected a failed nested diagnostic and explicit close')
    # Historical records have no structured cause or inner call_id. Accept
    # only the exact old local conflict, never an arbitrary transport failure.
    import run_resume
    try:
        _check(error.get('name') == 'coding_agent-uncertain-error' and error['result'].get('call_id', cid) == cid and
               run_resume.read_full_result_bytes(manager, rid, error['result']) ==
               b'[tool_error Conflict] unconfirmed worker result during linked poll',
               'unexpected diagnostic error')
    except (work.run_manager.RunError, run_resume.ResumeEvidenceError, OSError) as exc:
        raise work.Conflict('cannot verify failed diagnostic') from exc
    # Exclude only the diagnostic failure proved above, never edit its WAL.
    _report_journal(manager, [e for e in journal if e is not error])
    keys = work.claim_keys(claim)
    _check(keys and all(row['results'][k].get('settled') == rid for k in keys),
           'reconciled presentation not settled')
    return set(keys)


def _completed_release(row, manager, event):
    import work_closing
    import work_exit
    import work_return
    claim = event['claim']
    rid = claim['run_id']
    _, manifest = work_return._matching(manager, row['root_id'], claim, row)
    _check(manifest and manifest['status'] == event['status'] and not manifest.get('control')
           and not claim.get('run_unverified') and claim.get('created') and claim.get('proof')
           and claim['presented'] == claim['keys'] and work_return._presenting_claim(row, rid) == claim,
           'prior return not released')
    journal = work_return._terminal_evidence(manager, claim, manifest)
    _report_journal(manager, journal)
    seal = claim.get('close_only')
    _check((event['action'] == 'run_done' and event['status'] == 'done') or
           (not seal and event['action'] == 'run_ended_after_response' and work_exit.exhausted(journal)),
           'prior return incomplete')
    if seal:
        prior = row['history'][seal['revision'] - 1]
        _check(prior['action'] in ('defer', 'block') and prior['origin']['run_id'] == rid
               and work._authored(row, prior, 'coding_session') and seal == work_closing.seal(
                   claim, row['start_seal'], prior['origin'], prior['action'], prior['revision']),
               'prior decision changed')
        work_closing._decision_result(manager, row, prior, journal)
        if prior.get('report_required'):
            _check(any(e['action'] == 'report' and e.get('decision_revision') == prior['revision']
                       and e.get('report_receipt', {}).get('delivery_key') == prior['report_key']
                       for e in row['history'][event['revision']:]), 'prior notice unconfirmed')
    else:
        _check(not claim.get('stop_requested'), 'prior return stopped')
    keys = work.claim_keys(claim)
    _check(keys and all(row['results'][k].get('settled') == rid for k in keys), 'prior presentation not settled')
    return set(keys)


def prior_authors(base, row, manager, cutoff, results, *, current=None, independent):
    """Reopen the same pre-decision history both now and before first append.

    An independent window cannot fall back to the original promise after an
    interrupted return. Nor can a fresh claim launder an older presentation.
    Only the author of the current draft must still be running at decision.
    """
    import work_return
    owners = {row['results'][k]['shown']['run_id'] for k in results}
    keys, authors = set(), set()
    for event in reversed(row['history'][:cutoff]):
        if event['action'] == 'reconcile':
            claim = event['problem'].get('reconciled_run') or {}
            if not claim.get('proof'):
                continue
            if independent or (claim.get('run_unverified') and claim['run_id'] in owners):
                keys.update(_reconciled_release(base, row, manager, event, current))
                authors.update((claim['run_id'], event['origin']['run_id']))
        elif event['action'] in ('run_done', 'run_ended_after_response'):
            claim = event['claim']
            if independent or claim['run_id'] in owners:
                keys.update(_completed_release(row, manager, event))
                authors.add(claim['run_id'])
        else:
            continue
        independent = False  # earlier returns count only if cited
    if keys:
        check_resets(manager, authors)
        _check(work_return._unchanged(base, row, keys) and all(
            not row['results'][k].get('superseded') and work_return.presentation_valid(manager, row, k)
            for k in keys), 'prior result changed')
    return authors
