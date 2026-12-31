"""Private manual joins. SQL filters candidates, never supplies displayed fields."""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import json

import forks_activity as catalogue
import forks_activity_facts as facts
import forks_activity_scope as scope
import forks_runs as runs


def _message(store, owner, address, version):
    import forks_history as history
    from forks_selection import _original
    from memory_provenance import telegram_revision
    with history.scope(store, owner) as view:
        hit = history.open_source(store, view, address, version)
        runs._require(hit and hit['chat'] == owner and not hit.get('caution'))
        event, _ = _original(store, view.place, address[5:], version)
        revision = telegram_revision(event)
        runs._require(revision and revision[1] == 'original' and revision[0][0] == owner
                      and hit['message_direction'] in ('in', 'out') and 0 < revision[0][1] < 2**63)
        return hit['message_direction'], revision[0][1]


def _filters(query):
    fields = {}
    for term in query.split():
        key, sep, word = term.partition(':')
        runs._require(key in ('status', 'model', 'tool', 'outcome', 'run') and key not in fields
                      and sep and word and len(word) <= 256)
        fields[key] = word
    runs._require(fields)
    return fields


def _candidates(db, choices, message, fields):
    # Start with a PK seek per approved run, even for common predicates.
    conditions, params = [], []
    if message:
        conditions.append('EXISTS (SELECT 1 FROM message WHERE run_id=r.id AND direction=? AND mid=?)')
        params.extend(message)
    if 'status' in fields:
        conditions.append('r.status=?')
        params.append(fields['status'])
    if 'model' in fields:
        conditions.append('EXISTS (SELECT 1 FROM step WHERE run_id=r.id AND model=?)')
        params.append(fields['model'])
    tests = []
    base_count = len(params)
    for key in ('tool', 'outcome'):
        if key in fields:
            tests.append(key + '=?')
            params.append(fields[key])
    if tests:
        conditions.append("EXISTS (SELECT 1 FROM step WHERE run_id=r.id AND kind='tool_result' "
                          "AND result_id IN (SELECT value FROM json_each(?)) AND "
                          + ' AND '.join(tests) + ')')
    where = ' AND '.join(conditions) or '1'
    for rid in choices:
        if 'run' in fields and fields['run'] != rid:
            continue
        values = params.copy()
        if tests:
            values.insert(base_count, json.dumps([c.source for c in choices[rid]]))
        row = db.execute(f'SELECT version, {where} FROM run r WHERE id=?', (*values, rid)).fetchone()
        if not row or row[1]:
            yield rid, row[0] if row else None


def _verified(snapshot, data, choices, fields, relation, trace, anchor):
    approved = {}
    for choice in choices:
        try:
            item = runs._checked(snapshot, choice)
        except runs._UNAVAILABLE:
            if choice == anchor:
                raise
            continue
        approved[choice.source] = dict(address=item['address'], version=item['version'])
    if not approved:
        return []
    steps = data['steps']
    if 'status' in fields and data['status'] != fields['status']:
        return []
    models = [s for s in steps if s['kind'].startswith('model_')]
    if 'model' in fields and not any(s.get('model') == fields['model'] for s in models):
        return []
    by_result = {s['result_id']: s for s in steps if s['kind'] == 'tool_result'
                 and s.get('result_id') in approved}
    common = dict(run_id=data['run_id'], status_at_close=data['status'], created_at=data['created_at'],
                  relation=relation)
    rows = []
    if trace:
        for step in models:
            # No model input/output locators, message counts or private content.
            public = {key: step[key] for key in ('kind', 'at', 'seq', 'call_id', 'model', 'duration_ms',
                                                  'usage', 'not_dispatched') if key in step}
            rows.append(dict(common, **public, text=step['kind']))
    for source, ref in approved.items():
        if source == 'RECAP.md':
            if 'tool' not in fields and 'outcome' not in fields:
                recap = next(s for s in steps if s['kind'] in ('recap_written', 'recap_recovered'))
                rows.append(dict(common, **ref, **recap, text='RECAP.md'))
            continue
        step = by_result.get(source)
        if not step:
            continue
        if all(step.get(k) == fields[k] for k in ('tool', 'outcome') if k in fields):
            rows.append(dict(common, **ref, **step, text=step.get('tool', 'tool_result')))
    rows.sort(key=lambda r: r.get('seq', float('inf')))
    return rows


def navigate(store, owner, *, action, address, version, query, limit, offset, link_version):
    epoch = catalogue.ticket(store.root, owner)
    trace = action == 'trace'
    fields = _filters(query) if action == 'filter' else {}
    message = None
    if action == 'follow' and address.startswith('life:'):
        message = _message(store, owner, address, version)
    selected = runs._selection(store.root, owner)
    choices = defaultdict(list)
    anchor = None
    for choice in selected:
        if choice.version and choice.review_id:  # no metadata expansion for legacy body pins
            choices[choice.run_id].append(choice)
            if choice.address == address and choice.version == version:
                anchor = choice
    if not message and not fields:
        runs._require(anchor)
        choices = {anchor.run_id: choices[anchor.run_id]}
    relation = (('origin_reference' if message[0] == 'in' else 'reply_receipt') if message else
                'same_run' if anchor else 'filter_match')
    with catalogue._index(store.root, owner) as db:
        candidates = list(_candidates(db, choices, message, fields))
    rows, checked = [], []
    for rid, digest in candidates:
        runs._require(catalogue.ticket(store.root, owner) == epoch)
        if digest is None:
            continue
        try:
            snapshot, data = facts.load(store.root.parent, owner, rid, need_sent=relation == 'reply_receipt')
            runs._require(data['version'] == digest and scope.eligible(snapshot, data))
            if message:
                runs._require(message[1] in data['origins' if message[0] == 'in' else 'sent'])
            items = _verified(snapshot, data, choices[rid], fields, relation, trace, anchor)
            if relation == 'reply_receipt':
                for item in items:
                    item['reply_receipt_seq'] = data['receipt_seq'][message[1]]
        except runs._UNAVAILABLE:
            continue
        if items:
            checked.append((snapshot._replace(refs={}), {'kind': data['kind'], 'run_id': rid}))
        rows.extend(item for item in items if trace or item['address'] != address)
    if anchor and not checked:
        return dict(ok=False, reason='activity_anchor_or_index_unavailable')
    for snapshot, profile in checked:
        runs._require(scope.eligible(snapshot, profile))
        runs._stable(snapshot)
    if message:
        runs._require(message == _message(store, owner, address, version))
        if relation == 'reply_receipt':
            for snapshot, _ in checked:
                facts.verify_transport(snapshot, message[1])
    runs._require(selected == runs._selection(store.root, owner))
    rows.sort(key=lambda r: (r['created_at'], r['run_id']), reverse=True)
    stamp = sha256(json.dumps([epoch, action, address, version, fields, rows], sort_keys=True).encode()).hexdigest()
    runs._require(catalogue.ticket(store.root, owner) == epoch)
    if offset and (link_version != stamp or offset >= len(rows)):
        return dict(ok=False, reason='activity_changed_restart')
    end = offset + limit
    coverage = dict(partial=True, scope='indexed closed private runs with version-reviewed sources only',
                    excludes='Stale, missing, unreviewed and mixed evidence; partial and media deliveries. '
                             'Index may be outdated. Check a known original via runs/open.',
                    caution='References may include reply targets. Order within one journal is not causation. '
                            'No inference of message coverage, delivery from tool outcome, or absence from a miss.')
    return dict(results=rows[offset:end], coverage=coverage, link_version=stamp,
                next_offset=end if end < len(rows) else None)
