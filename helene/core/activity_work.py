"""Activity SQL: stored work decisions, schedules, Forge and Telegram outbox facts.

No imports of the live stores: in particular, opening TelegramOutbox runs recovery.
All rows describe the indexed cut, not authority to act or evidence of a human read.
TASK.md owns current work. Ordinary event intents are not commits. Linked history
lives *inside* its card. A card's cached ACK never substitutes for the outbox.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import stat


SCHEMA = """
CREATE TABLE task(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    source TEXT, task_id TEXT, kind TEXT, status TEXT, phase TEXT, revision INTEGER,
    created_at TEXT, updated_at TEXT, closed_at TEXT, goal TEXT, next_move TEXT, reason TEXT,
    source_run TEXT, source_call TEXT, chat_id TEXT, principal_id TEXT, scope TEXT,
    decision_run TEXT, claim_run TEXT, wait_for TEXT, due_epoch REAL, report_required INTEGER,
    reporting_choice INTEGER, report_state TEXT, desire_id TEXT, forge_task_id TEXT,
    coordinator_task_id TEXT, coordinator_review_id TEXT, proposal_id TEXT, start_seal TEXT);
CREATE INDEX task_identity ON task(source,task_id);
CREATE INDEX task_chat ON task(chat_id,source_run,source_call);
CREATE INDEX task_forge ON task(forge_task_id);
CREATE TABLE task_run(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    source TEXT, task_id TEXT, role TEXT, run_id TEXT, call_id TEXT, ordinal INTEGER);
CREATE INDEX task_run_record ON task_run(record_id);
CREATE INDEX task_run_id ON task_run(run_id,call_id);
CREATE TABLE task_message(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    source TEXT, task_id TEXT, chat_id TEXT, message_id INTEGER, ordinal INTEGER);
CREATE INDEX task_message_record ON task_message(record_id);
CREATE INDEX task_message_id ON task_message(chat_id,message_id);
CREATE TABLE task_event(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    source TEXT, task_id TEXT, at TEXT, kind TEXT, action TEXT, revision INTEGER,
    from_status TEXT, to_status TEXT, status TEXT, phase TEXT, report_state TEXT,
    run_id TEXT, call_id TEXT, claim_run TEXT, message_id INTEGER, unit_id TEXT,
    review_id TEXT, generation TEXT, seq INTEGER, tool TEXT);
CREATE INDEX task_event_record ON task_event(record_id);
CREATE INDEX task_event_id ON task_event(source,task_id,revision);
CREATE INDEX task_event_run ON task_event(run_id,call_id);
CREATE TABLE task_worker(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, relation TEXT, forge_task_id TEXT, unit_id TEXT, result_key TEXT);
CREATE INDEX task_worker_record ON task_worker(record_id);
CREATE INDEX task_worker_id ON task_worker(forge_task_id,unit_id);
CREATE TABLE task_review(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, forge_task_id TEXT, review_id TEXT, review_task_id TEXT, result_key TEXT);
CREATE INDEX task_review_record ON task_review(record_id);
CREATE TABLE forge_unit(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, family TEXT, unit_id TEXT, document TEXT, parent_unit_id TEXT,
    status TEXT, phase TEXT, role TEXT, generation TEXT, run_id TEXT, model TEXT,
    created_at TEXT, finished_at TEXT, result_sha256 TEXT);
CREATE INDEX forge_unit_id ON forge_unit(task_id,unit_id,document);
CREATE TABLE forge_review(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, review_id TEXT, document TEXT, review_task_id TEXT, verification_task_id TEXT,
    subject_sha256 TEXT, candidate_sha256 TEXT, verdict TEXT, decision TEXT, status TEXT,
    verification_id TEXT, result_sha256 TEXT, outcome_sha256 TEXT);
CREATE INDEX forge_review_id ON forge_review(task_id,review_id);
CREATE TABLE schedule(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    ordinal INTEGER, alarm_id TEXT, kind TEXT, status TEXT, author TEXT, created_at TEXT,
    due_at TEXT, recur TEXT, target TEXT, target_id TEXT, goal TEXT, promise_chat_id TEXT,
    creator_run TEXT, creator_call TEXT, after_run TEXT, claim_run TEXT, opened_run_id TEXT,
    work_id TEXT, forge_task_id TEXT, unit_id TEXT, swapped_from TEXT);
CREATE INDEX schedule_record ON schedule(record_id);
CREATE INDEX schedule_id ON schedule(alarm_id);
CREATE INDEX schedule_work ON schedule(work_id);
CREATE TABLE wake(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    source TEXT, state TEXT, chat_id TEXT, message_id INTEGER, message_ts REAL, sender_id TEXT,
    kind TEXT, task_id TEXT, unit_id TEXT);
CREATE INDEX wake_record ON wake(record_id);
CREATE TABLE core_event(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    event_id TEXT, ts REAL, kind TEXT, source TEXT, dedup_key TEXT, task_id TEXT, unit_id TEXT,
    review_id TEXT, status TEXT, verdict TEXT, chat_id TEXT, result_sha256 TEXT, outcome_sha256 TEXT);
CREATE INDEX core_event_key ON core_event(dedup_key);
CREATE TABLE core_event_state(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    category TEXT, token TEXT, value TEXT);
CREATE INDEX core_event_state_record ON core_event_state(record_id);
CREATE INDEX core_event_state_token ON core_event_state(token);

CREATE TABLE delivery_intent(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    entry_id TEXT, outbox_key TEXT, random_id INTEGER, run_id TEXT, call_id TEXT, purpose TEXT,
    chat_id TEXT, peer_id INTEGER, topic_id INTEGER, reply_to INTEGER, kind TEXT,
    payload_sha256 TEXT, media_kind TEXT, voice_note INTEGER, addressed INTEGER, created_at TEXT);
CREATE INDEX delivery_entry ON delivery_intent(entry_id);
CREATE UNIQUE INDEX delivery_key ON delivery_intent(outbox_key);
CREATE INDEX delivery_invocation ON delivery_intent(run_id,call_id);
CREATE INDEX delivery_chat ON delivery_intent(chat_id);
CREATE TABLE delivery_observed(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    chat_id TEXT, message_id INTEGER, field TEXT, ordinal INTEGER);
CREATE INDEX delivery_observed_record ON delivery_observed(record_id);
CREATE INDEX delivery_observed_id ON delivery_observed(chat_id,message_id);
CREATE TABLE delivery_event(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    entry_id TEXT, seq INTEGER, event_id TEXT, at TEXT, kind TEXT, attempts INTEGER,
    attempt_event_id TEXT, state TEXT, message_id INTEGER, reason TEXT, file_proof INTEGER);
CREATE INDEX delivery_seq ON delivery_event(entry_id,seq);
CREATE INDEX delivery_event_id ON delivery_event(entry_id,event_id);

-- A broken journal, including a bad suffix or an unresolved repair, cannot
-- corroborate a receipt. Keep the intent addressable even when that happens.
CREATE VIEW delivery AS
SELECT i.*, coalesce(e.state,'unknown') AS state, e.at AS updated_at,
       e.attempt_event_id, e.message_id,
       CASE WHEN e.state='accepted' THEN e.record_id END AS receipt_record_id
FROM delivery_intent AS i
LEFT JOIN delivery_event AS e ON e.record_id=(
    SELECT x.record_id FROM delivery_event x WHERE x.entry_id=i.entry_id ORDER BY x.seq DESC LIMIT 1)
 AND e.seq=(SELECT count(*) FROM delivery_event x WHERE x.entry_id=i.entry_id)
 AND NOT EXISTS (SELECT 1 FROM record r WHERE r.path='memory/.state/telegram_outbox/entries/'||i.entry_id||'.jsonl'
                 AND (coalesce(r.issue,'')<>'' OR r.line>e.seq))
 AND NOT EXISTS (SELECT 1 FROM record r WHERE r.path='memory/.state/telegram_outbox/quarantine/.'||i.entry_id||'.jsonl.repair')
 AND CASE WHEN e.state='accepted' THEN verify_journal(e.record_id) ELSE 1 END;

CREATE TABLE task_report(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, interim INTEGER, revision INTEGER, card_state TEXT, outbox_key TEXT,
    purpose TEXT, run_id TEXT, call_id TEXT, chat_id TEXT, reply_to INTEGER,
    draft_sha256 TEXT, attempt_event_id TEXT, card_message_id INTEGER, card_random_id INTEGER);
CREATE INDEX task_report_record ON task_report(record_id);
CREATE INDEX task_report_key ON task_report(outbox_key);
-- In particular, 'unknown' on the card can coexist with a later outbox ACK.
-- Notices never settle a final report. No inference from timestamps or prose.
CREATE VIEW report_receipt AS
SELECT r.*, CASE WHEN e.message_id IS NOT NULL THEN 'accepted' ELSE 'unknown' END AS state,
       e.message_id, e.record_id AS receipt_record_id, d.record_id AS intent_record_id, e.at AS accepted_at
FROM task_report r LEFT JOIN delivery_intent d ON r.outbox_key=d.outbox_key
 AND r.purpose=d.purpose AND r.run_id=d.run_id AND r.call_id=d.call_id AND d.kind='text'
 AND r.chat_id=d.chat_id AND r.reply_to=d.reply_to AND r.draft_sha256=d.payload_sha256
LEFT JOIN delivery_event e ON e.record_id=(SELECT receipt_record_id FROM delivery WHERE record_id=d.record_id)
 AND r.card_state IN ('accepted','unknown','queued')
 AND (r.purpose='tool:linked_report' OR (r.attempt_event_id=e.attempt_event_id AND d.addressed=0))
 AND ((r.card_state='accepted' AND r.card_message_id=e.message_id AND r.card_random_id=d.random_id)
      OR (r.card_state<>'accepted' AND r.card_message_id IS NULL AND r.card_random_id IS NULL));
"""


# A bounded-depth source inventory, not a walk through Forge worktrees, staged
# Telegram media, generated boards or arbitrary filesystem references in records.
_UNIT = {'*.json': 'json', 'events.jsonl': 'jsonl', 'payloads': {'*.txt': 'blob'}}
_FORGE = {'task.json': 'json', 'events.jsonl': 'jsonl', 'control.json': 'json',
          'coordinator-checkpoint.json': 'json',
          **{family: {'*': _UNIT} for family in ('agents', 'verifications', 'processes')},
          'reviews': {'*': {'record.json': 'json', 'subject.json': 'json',
                            'author-disposition.json': 'json',
                            'verification': {'report.json': 'json',
                                             'evidence': {'report.json': 'json', '*.txt': 'blob'}},
                            'completion-events': {'*.json': 'json'}}}}
_LAYOUT = {
    'tasks.json': 'text',  # top-level array
    'work': {'tasks': {'*': {'TASK.md': 'text', 'events.jsonl': 'jsonl'}},
             'linked': {'*': {'TASK.md': 'text'}}},
    '.forge': {'tasks': {'*': _FORGE}, 'wake_seen.json': 'text'},
    '.state': {'telegram_outbox': {'entries': {'*.jsonl': 'jsonl'}, 'quarantine': {'*.repair': 'text'}},
               'core_events.jsonl': 'jsonl', 'core_events_delivered.json': 'json', 'group_wakes.json': 'json'},
}


def _walk(path, spec):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_reparse_tag', 0):
        return
    if isinstance(spec, str):
        if stat.S_ISREG(info.st_mode):
            yield path, spec
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    if any(key.startswith('*') for key in spec):
        for child in path.iterdir():
            match = spec.get(child.name) or spec.get('*' + child.suffix) or spec.get('*')
            if match:
                yield from _walk(child, match)
    else:
        for name, child_spec in spec.items():
            yield from _walk(path / name, child_spec)


def files(base: Path):
    yield from _walk(base.absolute(), {'memory': _LAYOUT})


def _require(ok, label):
    if not ok:
        raise ValueError(label)


def _unique(pairs):
    row = dict(pairs)
    _require(len(row) == len(pairs), 'duplicate JSON key')
    return row


def _card(value):
    lines = value.replace('\r\n', '\n').split('\n')
    _require(lines[0] == '---', 'missing TASK.md header')
    row = {}
    for line in lines[1:]:
        if line == '---':
            return row
        name, sep, raw = line.partition(':')
        name = name.strip()
        _require(sep and name and name not in row, 'ambiguous TASK.md header')
        row[name] = json.loads(raw, object_pairs_hook=_unique)
    raise ValueError('unfinished TASK.md header')


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _digest(value):
    return _hash(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False))


def _optional(row, keys):
    return {k: row.get(k) for k in keys.split()}


def _event(put, source, task_id, event, unit_id=None):
    origin = event.get('origin') or {}
    claim = event.get('claim') or {}
    _require(isinstance(event['at'], str), 'missing task event timestamp')
    put('task_event', source=source, task_id=task_id,
        kind=event['action'] if source == 'linked' else event['kind'],
        run_id=event.get('run_id') or origin.get('run_id'), call_id=event.get('call_id') or origin.get('call_id'),
        claim_run=event.get('claim_run') or claim.get('run_id'),
        unit_id=unit_id or event.get('agent_id') or event.get('verification_id') or event.get('process_id'),
        **_optional(event, 'at action revision from_status to_status status phase report_state message_id review_id generation seq tool'))


def _receipt(report):
    receipt = report.get('receipt') or {}
    mid, random_id = receipt.get('message_id'), receipt.get('random_id')
    if report['state'] == 'accepted':
        _require(set(receipt) == {'message_id', 'random_id'} and type(mid) is int and mid > 0
                 and type(random_id) is int and random_id, 'invalid card receipt')
    else:
        _require(not receipt, 'unexpected card receipt')
    return dict(card_state=report['state'], card_message_id=mid, card_random_id=random_id)


def _ordinary_reports(put, tid, c):
    source = c['source']
    archived = c.get('notices', {})
    reports = list(archived.items())
    if c.get('report'):
        reports.append((None, c['report']))
    for archived_key, report in reports:
        revision = report.get('notice_revision')
        key = 'continuity-report:' + tid
        if revision is not None:
            _require(type(revision) is int and revision > 0, 'invalid notice revision')
            key += ':notice:' + str(revision)
        chat, ids = source['chat_id'], source['message_ids']
        _require(c['report_required'] is True and source['kind'] == 'chat_turn'
                 and source['scope'] in ('owner', 'family', 'known') and chat == source['principal_id']
                 and re.fullmatch('[1-9][0-9]*', chat) and ids and type(ids[-1]) is int
                 and (archived_key is None or (revision and archived_key == key))
                 and report.get('outbox_key', key) == key, 'continuity report binding')
        put('task_report', task_id=tid, interim=revision is not None, revision=revision,
            outbox_key=report.get('outbox_key'), purpose='tool:continuity_report',
            run_id='schedule:' + key, call_id='report', chat_id=chat, reply_to=ids[-1],
            draft_sha256=_hash(report['text']), attempt_event_id=report.get('attempt_event_id'), **_receipt(report))


def _linked_reports(put, row):
    # Snapshots are written on change. Keep the last one per decision, including
    # previous blocker notices after the same promise has resumed.
    snapshots = {}
    report = None
    for event in row['history']:
        if event.get('report_snapshot'):
            report = event['report_snapshot']
            snapshots[report['decision_revision']] = report
    current = row.get('report')
    if not current:
        _require(not snapshots, 'missing linked report')
        return
    _require(current == report, 'linked report differs from last snapshot')
    for rev, rep in snapshots.items():
        if rev is None and current['decision_revision'] is not None:
            continue
        d, draft, address = rep['delivery'], rep['draft'], row['address']
        peer, topic = _tg(address['room'], False), address['topic']
        chat = str(peer) if topic is None else f'{peer}__topic__{_tg(topic)}'
        _require(rep['promise']['address'] == address and rep['promise']['required'] is True
                 and address['channel'] == 'telegram' and chat == address['chat'] == address['delivery_chat']
                 and type(address['reply_to']) is int and address['reply_to'] in address['messages'],
                 'linked report address')
        if rev is not None:
            _require(type(rev) is int and rev > 0 and rev <= row['revision'], 'linked decision revision')
            decision = row['history'][rev - 1]
            _require(decision['action'] in ('finish', 'block', 'drop') and
                     bool(rep.get('interim')) == bool(decision.get('blocked_by')), 'linked report kind')
        sha = _hash(draft['text']) if draft else None
        if draft:
            _require(rev and draft['sha256'] == sha and draft['decision_revision'] == rev
                     and d['idempotency_key'] == f"linked-report:{row['root_id']}:{rev}:{sha}", 'linked draft identity')
        put('task_report', task_id=row['id'], revision=rev, interim=bool(rep.get('interim')),
            outbox_key=d.get('idempotency_key'), purpose='tool:linked_report', run_id=d.get('run_id'),
            call_id=d.get('call_id'), chat_id=address['chat'], reply_to=address['reply_to'],
            draft_sha256=sha, **_receipt(d))


def _task(put, source, path_id, row):
    tid = row['id']
    _require(tid == ('linked-' if source == 'linked' else '') + path_id, 'task path mismatch')
    identity = dict(source=source, task_id=tid)
    runs = []
    decision = claim = report_state = None
    attrs = {}
    if source == 'work':
        _require(row['schema'] == 'praxis.work.card.v1', 'unknown task schema')
        kind, status = row['kind'], row['status']
        runs = row.get('run_ids', [])
        _require(isinstance(runs, list), 'bad task runs')
        c = row.get('continuity') or {}
        src = c.get('source') or {}
        chat, ids = src.get('chat_id'), src.get('message_ids', [])
        rid, call = src.get('run_id'), src.get('call_id')
        claim = (c.get('claim') or {}).get('run_id')
        decision = c.get('decided_by') or row.get('decision_run')
        report_state = (c.get('report') or {}).get('state')
        attrs.update(**_optional(row, 'phase revision created_at updated_at closed_at desire_id'),
                     **_optional(src, 'scope principal_id'), due_epoch=c.get('when') or None,
                     **_optional(c, 'next_move reason wait_for report_required reporting_choice'))
        if kind == 'continuity':
            _require(rid and type(c['report_required']) is bool, 'invalid continuity source')
            if 'ingress_id' in src or 'owner_stamp' in src or str(chat).startswith('window'):
                import activity_desktop
                activity_desktop.ordinary(put, row)
            else:
                _ordinary_reports(put, tid, c)
            for worker in (c.get('workers') or ([c] if c.get('forge_task') else [])):
                put('task_worker', task_id=tid, relation='selected', forge_task_id=worker['forge_task'], unit_id=worker['forge_agent'])
            for root, unit in c.get('consumed_forge', []):
                put('task_worker', task_id=tid, relation='consumed', forge_task_id=root, unit_id=unit)
    elif source == 'linked':
        _require(row['schema'] == 'praxis.work.linked.pilot.v2' and row['root_id'] == path_id
                 and row.pop('state_sha256') == _digest(row) and row['revision'] == len(row['history']),
                 'invalid linked card')
        first = row['history'][0]
        kind, status = 'linked', row.get('author_phase')
        chat, ids = row['address']['chat'], row['address']['messages']
        rid, call = row['source_run'], first['origin']['call_id']
        _require(first['action'] == 'accept' and first['origin']['run_id'] == rid, 'linked source mismatch')
        claim = (row.get('claim') or {}).get('run_id')
        report_state = ((row.get('report') or {}).get('delivery') or {}).get('state')
        attrs.update(**_optional(row, 'phase revision updated_at next_move reason reporting_choice start_seal'),
                     forge_task_id=path_id, scope=row['address']['scope'], created_at=first['at'],
                     report_required=True if row.get('report') else row.get('reporting_choice'))
        for index, event in enumerate(row['history'], 1):
            _require(event['revision'] == index, 'linked history revision')
            _event(put, source, tid, event)
            if event['action'] in ('finish', 'block', 'drop', 'defer', 'resume', 'continue'):
                decision = (event.get('origin') or {}).get('run_id')
            if event['action'] in ('input', 'created', 'run_done', 'run_ended_after_response',
                                   'failed_before_presentation'):
                execution = event.get('run_id') or (event.get('claim') or {}).get('run_id')
                if execution and execution not in runs:
                    runs.append(execution)
        for key, result in row.get('results', {}).items():
            fact = result['fact']
            if fact.get('kind') == 'review':
                put('task_review', task_id=tid, forge_task_id=fact['task_id'], review_id=fact['review_id'],
                    review_task_id=fact['review_task_id'], result_key=key)
                for member in fact['members']:
                    put('task_worker', task_id=tid, relation='review_member',
                        forge_task_id=fact['review_task_id'], unit_id=member, result_key=key)
                continue
            put('task_worker', task_id=tid, relation='result', forge_task_id=fact.get('task_id'),
                unit_id=fact.get('unit_id') or fact.get('agent_id'), result_key=key)
        if row['address'].get('channel') == 'window':
            import activity_desktop
            activity_desktop.linked(put, row)
        else:
            _linked_reports(put, row)
    else:
        kind, status = 'forge', row.get('status')
        ctx = row.get('run_context') or {}
        proof = row.get('linked_work') or {}
        if proof:
            _require(proof['root_id'] == tid and proof['seal'] == _digest({k: v for k, v in proof.items() if k != 'seal'}),
                     'invalid linked start receipt')
        rid, call = ctx.get('run_id'), (proof.get('origin') or {}).get('call_id')
        chat = ctx.get('origin_chat_id') or row.get('origin_chat')
        ids = ctx.get('origin_message_ids') or []
        attrs.update(**_optional(ctx, 'scope principal_id'), created_at=row.get('created'), updated_at=row.get('updated'),
                     **_optional(row, 'coordinator_task_id coordinator_review_id proposal_id'),
                     forge_task_id=tid, start_seal=proof.get('seal'), reporting_choice=proof.get('reporting_choice'))
    put('task', **identity, kind=kind, status=status, goal=row.get('goal'), chat_id=chat or None,
        source_run=rid, source_call=call, decision_run=decision, claim_run=claim, report_state=report_state, **attrs)
    for role, run, cid in (('source', rid, call), ('decision', decision, None), ('claim', claim, None)):
        if run:
            put('task_run', **identity, role=role, run_id=run, call_id=cid)
    for n, run in enumerate(runs):
        put('task_run', **identity, role='execution', run_id=run, ordinal=n)
    _require(isinstance(ids, list), 'invalid task messages')
    for n, mid in enumerate(ids):
        _require(type(mid) is int, 'invalid message id')
        put('task_message', **identity, chat_id=chat or None, message_id=mid, ordinal=n)


def _schedule(put, value):
    jobs = json.loads(value, object_pairs_hook=_unique)
    _require(isinstance(jobs, list), 'expected tasks.json array')
    for ordinal, job in enumerate(jobs):
        target = job.get('target') or ''
        origin = (job.get('linked') or {}).get('origin') or {}
        root, unit = job.get('after_forge') or (None, None)
        if job['kind'] == 'linked_window':
            root = target
        put('schedule', ordinal=ordinal, alarm_id=job['id'], kind=job['kind'], status=job['status'],
            created_at=job.get('created'), due_at=job.get('when'), forge_task_id=root, unit_id=unit,
            promise_chat_id=target[8:] if target.startswith('promise:') else None,
            creator_run=job.get('creator_run') or origin.get('run_id'), creator_call=origin.get('call_id'),
            claim_run=(job.get('claim') or {}).get('run_id'),
            **_optional(job, 'author recur target target_id goal after_run opened_run_id work_id swapped_from'))


def _group_wakes(put, data):
    for state in ('current', 'waiting'):
        for chat, wake in data.get(state, {}).items():
            stack = [wake]
            while stack:
                item = stack.pop()
                put('wake', source='group', state=state, chat_id=chat, message_id=item['message_id'],
                    **_optional(item, 'message_ts sender_id kind'))
                stack.extend(item.get('also_addressed') or [])
    for chat, ids in data.get('consumed', {}).items():
        for mid in ids:
            put('wake', source='group', state='consumed', chat_id=chat, message_id=mid)


def _core(put, name, row):
    if name == 'core_events.jsonl':
        p = row['payload']
        put('core_event', event_id=row['id'], kind=row['kind'], ts=row['ts'], source=row['source'],
            dedup_key=row.get('dedup_key'), unit_id=p.get('agent_id'), chat_id=p.get('origin_chat'),
            **_optional(p, 'task_id review_id status verdict result_sha256 outcome_sha256'))
        return
    # Internal queue tokens are not Telegram delivery keys. Preserve versions
    # rather than joining a review correction to an earlier acknowledgement.
    if 'delivered' not in row and 'attempts' not in row:
        row = {'delivered': row}
    for category, entries in row.items():
        if isinstance(entries, list):
            entries = dict.fromkeys(entries)
        for token, value in entries.items():
            put('core_event_state', category=category, token=token,
                value=json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value)


def _forge(put, parts, row):
    if parts[2] == 'wake_seen.json':
        seen = json.loads(row)
        _require(isinstance(seen, list), 'expected Forge wake array')
        for key in seen:
            tid, unit = key.split(':', 1)
            put('wake', source='forge', state='seen', task_id=tid, unit_id=unit)
        return
    tid, family = parts[3:5]
    if family == 'task.json':
        _task(put, 'forge', tid, row)
    elif parts[-1] == 'events.jsonl':
        _event(put, 'forge', tid, row, parts[5] if len(parts) > 5 else None)
    elif family == 'reviews':
        rid = parts[5]
        if parts[-1] == 'record.json':
            _require(row['id'] == rid and row['task_id'] == tid, 'Forge review path mismatch')
        meta = row.get('outcome') or row
        verification = row.get('verification') or {}
        put('forge_review', task_id=tid, review_id=rid, document='/'.join(parts[6:]),
            verification_id=row.get('verification_id'), result_sha256=row.get('result_sha256'),
            outcome_sha256=Path(parts[-1]).stem if parts[6]=='completion-events' else None,
            verification_task_id=row.get('verification_task_id') or verification.get('task_id'),
            candidate_sha256=row.get('candidate_sha256') or verification.get('candidate_sha256'),
            **_optional(meta, 'subject_sha256 review_task_id verdict decision status'))
    else:
        unit = parts[5] if len(parts) > 5 else None
        if parts[-1] == 'request.json':
            _require(row['task_id'] == tid and row['id'] == unit, 'Forge request path mismatch')
        put('forge_unit', task_id=tid, family=family if unit else 'coordinator', unit_id=unit,
            document='/'.join(parts[6:]) if unit else family,
            run_id=(row.get('run_context') or {}).get('run_id'), created_at=row.get('created'),
            finished_at=row.get('finished'),
            **_optional(row, 'parent_unit_id status phase role generation model result_sha256'))


def _number(value):
    _require(type(value) in (int, float) and math.isfinite(value), 'invalid number')
    return value


def _tg(value, positive=True):
    n = int(value)
    _require(str(n) == str(value) and -(1 << 63) <= n < (1 << 63) and (n > 0 if positive else n != 0),
             'invalid Telegram ID')
    return n


def _token(text, limit=256):
    _require(isinstance(text, str) and 0 < len(text) <= limit and not re.search(r'[\x00-\x1f\x7f]', text),
             'invalid intent identifier')
    return text


def _intent(put, entry, at, d):
    # Match the durable wire identity in telegram_outbox, not the tool name
    # or a recap. A file's payload digest is over staged bytes, not its caption.
    key = _token(d['key'], 512)
    random_id = int.from_bytes(hashlib.sha256(b'praxis.telegram.outbox.random-id.v1\0' + key.encode()).digest()[:8],
                               'big', signed=True) or 1
    _require(set(d) == {'key', 'kind', 'intent', 'delivery', 'payload', 'random_id'}
             and entry == 'outbox-' + _hash(key) and type(d['random_id']) is int
             and d['random_id'] == random_id, 'outbox intent identity')
    meta, route, payload = d['intent'], d['delivery'], d['payload']
    _require(set(route) == {'peer_id', 'topic_id', 'reply_to'} and isinstance(payload, dict), 'invalid outbox route')
    peer = _tg(route['peer_id'], False)
    topic = None if route['topic_id'] is None else _tg(route['topic_id'])
    reply = None if route['reply_to'] is None else _tg(route['reply_to'])
    address = set(meta) - {'run_id', 'call_id', 'purpose'}
    _require(address <= {'addressed_observed_message_id', 'addressed_observed_message_ids'}, 'unknown intent fields')
    chat = str(peer) if topic is None else f'{peer}__topic__{topic}'
    for field in sorted(address):
        mids = meta[field] if field.endswith('ids') else [meta[field]]
        _require(isinstance(mids, list) and all(type(m) is int and m > 0 for m in mids), 'invalid addressed intent')
        for ordinal, mid in enumerate(mids):
            put('delivery_observed', chat_id=chat, message_id=mid, field=field, ordinal=ordinal)
    media = voice = None
    if d['kind'] == 'text':
        text = payload['text']
        _require(set(payload) == {'text'} and isinstance(text, str) and text and '\0' not in text,
                 'invalid text payload')
        sha = _hash(text)
    else:
        sha, media = payload['sha256'], payload.get('media_kind', 'document')
        voice = payload.get('voice_note', False)
        name = _token(payload['visible_filename'], 240)
        fields = {'staged_relpath', 'visible_filename', 'mime', 'sha256', 'size', 'caption'}
        _require(d['kind'] == 'file' and set(payload) in (fields, fields | {'media_kind', 'voice_note'})
                 and media in ('document', 'audio', 'photo') and type(voice) is bool
                 and re.fullmatch('[a-f0-9]{64}', sha) and payload['staged_relpath'] == f'files/{entry}.blob'
                 and type(payload['size']) is int and payload['size'] > 0 and name not in ('.', '..')
                 and '/' not in name and '\\' not in name and isinstance(payload['caption'], str)
                 and len(payload['caption']) <= 4096 and '\0' not in payload['caption']
                 and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}', payload['mime']),
                 'invalid file payload')
    put('delivery_intent', entry_id=entry, outbox_key=key, random_id=random_id, chat_id=chat,
        run_id=_token(meta['run_id']), call_id=_token(meta['call_id']), purpose=_token(meta['purpose']),
        peer_id=peer, topic_id=topic, reply_to=reply, kind=d['kind'], payload_sha256=sha,
        media_kind=media, voice_note=voice, addressed=bool(address), created_at=at)


def _outbox(db, put, name, seq, row):
    entry, eid, at, kind, d = row['entry_id'], row['event_id'], row['at'], row['kind'], row['data']
    _require(set(row) == {'schema', 'entry_id', 'event_id', 'at', 'at_epoch', 'kind', 'data'}
             and row['schema'] == 'praxis.telegram.outbox.event.v1' and isinstance(d, dict)
             and name == entry + '.jsonl' and re.fullmatch('outbox-event-[0-9a-f]{32}', eid)
             and at.endswith('Z'), 'outbox event identity')
    datetime.fromisoformat(at[:-1] + '+00:00')
    _number(row['at_epoch'])
    state, attempts, attempt, mid = 'pending', 0, None, None
    if seq == 1:
        _require(kind == 'intent', 'outbox missing intent')
        _intent(put, entry, at, d)
    else:
        # Indexed prefix, not a mutable cross-file cache. A refresh can append,
        # replace or remove a journal without leaving a stale receipt behind.
        prev = db.execute('''SELECT state,attempts,attempt_event_id,message_id,file_proof FROM delivery_event
                             WHERE entry_id=? AND seq=?''', (entry, seq - 1)).fetchone()
        _require(prev and not db.execute('SELECT 1 FROM delivery_event WHERE entry_id=? AND event_id=?',
                                         (entry, eid)).fetchone(), 'outbox gap or duplicate')
        state, attempts, attempt, mid, prior_proof = prev
        if kind == 'accepted':
            # Late ACKs can follow a retry or a dead letter. An attempt alone
            # never implies acceptance. Old file ACKs lacked the extended proof.
            random_id, peer, topic, media, voice, sha = db.execute('''
                SELECT random_id,peer_id,topic_id,media_kind,voice_note,payload_sha256
                FROM delivery_intent WHERE entry_id=?''', (entry,)).fetchone()
            new = _tg(d['message_id'])
            _require(_tg(d['random_id'], False) == random_id and (mid is None or mid == new),
                     'outbox receipt disagrees with intent or prior receipt')
            extended = set(d) != {'message_id', 'random_id'}
            # Like TelegramOutbox._apply_event, allow a single legacy ACK but
            # never promote or discard proof by replaying a different receipt.
            _require(state != 'accepted' or prior_proof == extended, 'conflicting file receipt')
            if extended:
                _require(media and d == dict(message_id=new, random_id=random_id, peer_id=peer,
                                             topic_id=topic, media_kind=media, voice_note=bool(voice), sha256=sha),
                         'outbox file proof mismatch')
            state, mid = 'accepted', new
        elif kind == 'attempt':
            _require(state in ('pending', 'retry') and set(d) == {'attempt'} and type(d['attempt']) is int
                     and d['attempt'] == attempts + 1, 'invalid outbox attempt')
            state, attempt = 'in_flight', eid
        elif kind == 'retry':
            _require(state in ('pending', 'retry', 'in_flight') and type(d['attempt']) is int
                     and d['attempt'] == attempts + 1 and _number(d['delay_seconds']) >= 0
                     and set(d) == {'attempt', 'error', 'delay_seconds', 'next_attempt_at'}
                     and isinstance(d['error'], str), 'invalid outbox retry')
            _number(d['next_attempt_at'])
            state, attempts = 'retry', d['attempt']
        elif kind == 'released':
            _require(state == 'in_flight' and set(d) == {'reason', 'next_attempt_at'}
                     and isinstance(d['reason'], str), 'invalid outbox release')
            _number(d['next_attempt_at'])
            state = 'pending'
        elif kind == 'dead_letter':
            _require(state != 'accepted' and type(d['attempts']) is int and d['attempts'] >= attempts
                     and type(d['automatic']) is bool and set(d) == {'attempts', 'reason', 'automatic'}
                     and isinstance(d['reason'], str) and d['reason'], 'invalid outbox dead letter')
            state, attempts = 'dead_letter', d['attempts']
        elif kind == 'requeue':
            _require(state == 'dead_letter' and set(d) == {'reason'} and _token(d['reason'], 1000), 'invalid requeue')
            state, attempts = 'pending', 0
        else:
            raise ValueError('unknown outbox transition')
    put('delivery_event', entry_id=entry, seq=seq, event_id=eid, at=at, kind=kind, attempts=attempts,
        file_proof=extended if kind == 'accepted' else None,
        attempt_event_id=attempt, state=state, message_id=mid, reason=d.get('reason') or d.get('error'))


def index(db: sqlite3.Connection, record_id: int, relative: str, line: int, value):
    """Normalize one record. JSONL order is physical, including incremental appends."""
    rows = []

    def put(table, **fields):
        # Only local literal identifiers. Validate an entire multi-row source
        # before INSERT, so a bad nested value never leaves a half-indexed card.
        params = (record_id, *fields.values())
        for v in params:
            if v is not None:
                _require(isinstance(v, (int, float, str)), 'expected scalar in ' + table)
                if isinstance(v, int):
                    _require(-(1 << 63) <= v < (1 << 63), 'integer out of range')
                elif isinstance(v, str):
                    v.encode()
                else:
                    _number(v)
        rows.append((f"INSERT INTO {table}(record_id,{','.join(fields)}) VALUES({','.join('?' * len(params))})", params))

    parts = relative.split('/')
    name = parts[-1]
    try:
        if relative == 'memory/tasks.json':
            _schedule(put, value)
        elif parts[1] == 'work':
            if name == 'TASK.md':
                _task(put, 'linked' if parts[2] == 'linked' else 'work', parts[3], _card(value))
            else:
                _event(put, 'work', parts[3], value)
        elif parts[1] == '.forge':
            if value is not None:  # raw worker payloads are addressed via record
                _forge(put, parts, value)
        elif parts[2] == 'telegram_outbox':
            if parts[3] == 'entries':  # presence alone matters for a repair guard
                _outbox(db, put, name, line, value)
        elif name == 'group_wakes.json':
            _group_wakes(put, value)
        else:
            _core(put, name, value)
    except (TypeError, KeyError, AttributeError, IndexError, OverflowError, RecursionError) as exc:
        raise ValueError('invalid work record: ' + type(exc).__name__) from exc
    for sql, params in rows:
        db.execute(sql, params)
