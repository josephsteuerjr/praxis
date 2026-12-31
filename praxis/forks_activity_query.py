"""Private manual activity navigation. Index entries nominate journals, not facts.

Seek after the last *visible* key. A retired or rejected candidate does not
advance the visible cursor. Pagination is live, not a frozen inventory.
"""
from __future__ import annotations

from hashlib import sha256
import json

import forks_activity as catalog
import forks_activity_facts as facts
import forks_activity_scope as scope
import forks_runs as runs
from forks_activity_read import _message
from forks_runs import _require
from tool_report import OUTCOMES


def _hash(*args):
    return sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()


def _filters(query):
    fields = {}
    for term in query.split():
        key, sep, word = term.partition(':')
        _require(key not in fields and sep and word and key in ('status', 'kind', 'model', 'tool', 'outcome', 'after'))
        if key in ('model', 'tool'):
            _require(facts._id(word))
        else:
            _require(word in {'status': ('done', 'failed'), 'after': ('model_completed',),
                              'kind': ('chat_turn', 'wake', 'task_window', 'coding_window'),
                              'outcome': OUTCOMES | {'completed', 'not_applied'}}[key])
        fields[key] = word
    return fields


def _query(fields, message, before, ascending):
    # Bind values. Selecting by a rare observation should not open a single
    # unrelated WAL, even if the scope has thousands of eligible runs.
    conditions, params = [], []
    if before:
        conditions.append('(created,id)>(?,?)' if ascending else '(created,id)<(?,?)')
        params.extend(before)
    if message:
        conditions.append('id IN (SELECT run_id FROM message WHERE direction=? AND mid=?)')
        params.extend(message)
    for key in ('status', 'kind'):
        if key in fields:
            conditions.append(key + '=?')
            params.append(fields[key])
    if 'model' in fields:
        conditions.append('id IN (SELECT run_id FROM step WHERE model=?)')
        params.append(fields['model'])
    tests = []
    for key in ('tool', 'outcome'):
        if key in fields:
            tests.append(key + '=?')
            params.append(fields[key])
    if tests or 'after' in fields:
        tests.append('outcome IS NOT NULL' if 'outcome' in fields else "kind='tool_started'")
        if 'after' in fields:
            tests.append("EXISTS (SELECT 1 FROM step m WHERE m.run_id=s.run_id AND m.kind='model_completed' AND m.seq<s.seq)")
        conditions.append('id IN (SELECT run_id FROM step s WHERE ' + ' AND '.join(tests) + ')')
    order = 'ASC' if ascending else 'DESC'
    where = ' AND '.join(conditions) or '1'
    return f'SELECT id,version,created FROM run WHERE {where} ORDER BY created {order},id {order} LIMIT 32', params


def _match(data, fields, message):
    if any(fields[k] != data[k] for k in ('kind', 'status') if k in fields):
        return None
    if message:
        direction, mid = message
        if direction == 'in' and mid in data['origins']:
            return dict(relation='origin_reference')
        if direction == 'out' and mid in data['receipt_seq']:
            return dict(relation='reply_receipt', reply_receipt_seq=data['receipt_seq'][mid])
        return None
    steps = data['steps']
    models = [s for s in steps if s['kind'] == 'model_completed'
              and ('model' not in fields or s.get('model') == fields['model'])]
    if 'model' in fields and not models:
        return None
    if not fields.keys() & {'after', 'tool', 'outcome'}:
        return dict(model_seq=models[0]['seq']) if 'model' in fields else {}
    for s in steps:
        if 'tool' in fields and s.get('tool') != fields['tool']:
            continue
        if 'outcome' in fields:
            if s['kind'] not in facts.TOOL_EVENTS or s['outcome'] != fields['outcome']:
                continue
            hit = dict(matched_seq=s['seq'], start_seq=s['start_seq'], outcome=s['outcome'], event=s['kind'])
        elif s['kind'] == 'tool_started':
            hit = dict(matched_seq=s['seq'], start_seq=s['seq'], event=s['kind'])
        else:
            continue
        if 'tool' in s:
            hit['tool'] = s['tool']
        if 'after' in fields:
            previous = next((m for m in reversed(models) if m['seq'] < hit['start_seq']), None)
            if not previous:
                continue
            hit['model_seq'] = previous['seq']
        return hit
    return None


class _Page:
    def __init__(self, store, owner, generation):
        self.store, self.owner, self.generation = store, owner, generation
        self.checked = []
        self.receipt_mid = None

    def load(self, rid, *, digest=None, sent=False, references=None):
        # Do not let select() treat a revoked query as one missing journal.
        if catalog.ticket(self.store.root, self.owner) != self.generation:
            raise RuntimeError('activity access changed')
        _require(facts._id(rid) and ':' not in rid)
        if digest is None:
            with catalog._index(self.store.root, self.owner, generation=self.generation) as db:
                digest, = db.execute('SELECT version FROM run WHERE id=?', (rid,)).fetchone()
        snapshot, data = facts.load(self.store.root.parent, self.owner, rid,
                                    need_sent=sent, references=references)
        _require(data['version'] == digest and scope.eligible(snapshot, data))
        return snapshot, data

    def identity(self, data):
        return dict(address='activity:' + data['run_id'], version=_hash(self.generation, data['version']),
                    run_id=data['run_id'], created_at=data['created_at'], run_kind=data['kind'],
                    status_at_close=data['status'])

    def candidates(self, fields, message, before, ascending):
        while True:
            sql, params = _query(fields, message, before, ascending)
            with catalog._index(self.store.root, self.owner, generation=self.generation) as db:
                # Release each bounded read transaction before opening originals.
                candidates = db.execute(sql, params).fetchall()
            if not candidates:
                return
            yield from candidates
            rid, _, created = candidates[-1]
            _require(isinstance(created, str) and isinstance(rid, str))
            before = (created, rid)

    def select(self, fields, message, before, count, ascending=False):
        rows = []
        for rid, digest, created in self.candidates(fields, message, before, ascending):
            try:
                snapshot, data = self.load(rid, digest=digest, sent=bool(message and message[0] == 'out'))
                _require(data['created_at'] == created)
                match = _match(data, fields, message)
            except (*runs._UNAVAILABLE, OverflowError, IndexError):
                continue
            if match is not None:
                self.remember(snapshot, data)
                rows.append(dict(self.identity(data), **match, text='activity'))
                if len(rows) == count:
                    break
        return rows

    def remember(self, snapshot, data):
        self.checked.append((snapshot._replace(refs={}), {'kind': data['kind'], 'run_id': data['run_id']}))

    def verify(self):
        for snapshot, data in self.checked:
            _require(scope.eligible(snapshot, data))
            runs._stable(snapshot)
        for snapshot, _ in self.checked:
            facts.verify_transport(snapshot, self.receipt_mid)
        self.store.check()
        _require(catalog.ticket(self.store.root, self.owner) == self.generation)

    def reconciliation(self, source, reference):
        # An attempted reconcile_run in B names a call of A. Show the matching
        # recorded resolution in A, *not* that B caused it or Telegram accepted it.
        rid, call, outcome = reference
        try:
            _require(rid != source)
            snapshot, data = self.load(rid)
            receipt, = [s for s in data['steps'] if s['kind'] == 'tool_reconciled'
                        and s.get('call_id') == call and s['outcome'] == outcome]
        except (*runs._UNAVAILABLE, OverflowError, IndexError):
            return None
        self.remember(snapshot, data)
        return dict(self.identity(data), relation='matching_reconciliation',
                    seq=receipt['seq'], start_seq=receipt['start_seq'], outcome=outcome)

    def trace(self, address, version, offset, limit, cursor):
        refs = {}
        _require(address.startswith('activity:'))
        snapshot, data = self.load(address[9:], sent=True, references=refs)
        identity = self.identity(data)
        _require(identity['version'] == version)
        self.remember(snapshot, data)
        # A proven delivery replaces its own transport pointer, never the
        # earlier outcome of a different event (such as reply/in_doubt).
        by_seq = {s['seq']: s for s in data['steps'] + data['accepted']}
        steps = [by_seq[k] for k in sorted(by_seq)]
        stamp = _hash(address, version, steps)
        _require(not offset or (cursor == stamp and offset < len(steps)))
        end = offset + limit
        rows = []
        results = {s['start_seq'] for s in steps if 'start_seq' in s}
        for s in steps[offset:end]:
            item = {key: s[key] for key in ('seq', 'start_seq', 'start_missing', 'kind', 'at', 'model',
                    'tool', 'duration_ms', 'usage', 'not_dispatched', 'outcome') if key in s}
            if s['kind'] in ('tool_started', 'model_started') and s['seq'] not in results:
                item['outcome_missing'] = True
            if s['seq'] in refs and (link := self.reconciliation(data['run_id'], refs[s['seq']])):
                item['related'] = link
            rows.append(dict(identity, **item, text=s['kind']))
        return dict(results=rows, next_offset=end if end < len(steps) else None, link_version=stamp)


def navigate(store, owner, *, action, address, version, query, limit, offset, link_version):
    generation = catalog.ticket(store.root, owner, wide=True)
    if not generation:
        return dict(ok=False, reason='activity_metadata_access_off')
    page = _Page(store, owner, generation)
    coverage = dict(partial=True, scope='Indexed ordinary private done/failed journals only. No bodies.',
                    gaps='Missing, unreadable, mixed, changed or not yet indexed journals may be omitted. '
                         'A miss never establishes absence. Trace is selected events, not every seq.',
                    caution='Order within one WAL, not cause. Refused does not prove non-execution. '
                            'No inference of delivery or message coverage. Live pages: restart for newer rows.')
    if action == 'status':
        # An operational retry can concern an ineligible directory. Keep worker
        # telemetry operator-only; expose only actually verified visible edges.
        coverage['boundary'] = 'Verified creation-key extrema, not a continuous interval or a freshness guarantee.'
        for key in ('newest', 'oldest'):
            if edge := page.select({}, None, None, 1, ascending=key == 'oldest'):
                coverage[key] = edge[0]
        response = dict(results=[])
    elif action == 'trace':
        response = page.trace(address, version, offset, limit, link_version)
    else:
        fields = _filters(query)
        message = _message(store, owner, address, version) if action == 'follow' else None
        if message and message[0] == 'out':
            page.receipt_mid = message[1]
        def cursor(row, position):
            return row['run_id'] + ':' + _hash(generation, action, fields, address, version, position, row)
        before = None
        if offset:
            rid, _, _ = link_version.partition(':')
            snapshot, data = page.load(rid, sent=bool(message and message[0] == 'out'))
            match = _match(data, fields, message)
            _require(match is not None and link_version == cursor(dict(page.identity(data), **match, text='activity'), offset))
            page.remember(snapshot, data)
            before = (data['created_at'], rid)
        rows = page.select(fields, message, before, limit + 1)
        end = offset + limit
        response = dict(results=rows[:limit], next_offset=end if len(rows) > limit else None,
                        link_version=cursor(rows[limit-1], end) if len(rows) > limit else '')
        if message:
            _require(message == _message(store, owner, address, version))
    page.verify()
    return dict(response, coverage=coverage)
