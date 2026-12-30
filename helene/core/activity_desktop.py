"""Private Activity projections for Hélène. No imports of the live stores.

The local transport writes directly into a flat room archive. Neither Life,
a report card nor a successful tool result alone proves a Window delivery.
An acknowledgement means an exact archive witness, not a human read, an
active owner identity, or permission to resume, repair or send anything.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re

from activity_life import _paths, _row, _text
from activity_work import _digest, _hash, _require
from run_retention import _strict_json_loads


SCHEMA = '''
CREATE TABLE desktop_archive_data(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    chat_id TEXT, channel TEXT, archived INTEGER, ts TEXT, outgoing INTEGER, sender_name TEXT,
    sender_id TEXT, system INTEGER, kind TEXT, source_id TEXT, source TEXT, telegram_account TEXT,
    source_message_id TEXT, reply_to_message_id TEXT, edited INTEGER, deleted INTEGER, revision INTEGER,
    media_kind TEXT, media_path TEXT, delivery_key TEXT, message_id TEXT, text_chars INTEGER,
    inline_text TEXT, payload_sha256 TEXT, receipt_envelope INTEGER);
CREATE INDEX desktop_chat ON desktop_archive_data(chat_id,ts);
CREATE INDEX desktop_origin ON desktop_archive_data(chat_id,source_id) WHERE source_id IS NOT NULL;
CREATE INDEX desktop_telegram ON desktop_archive_data(telegram_account,chat_id,source_message_id)
    WHERE source_message_id IS NOT NULL;
CREATE INDEX desktop_key ON desktop_archive_data(chat_id,delivery_key,archived) WHERE delivery_key IS NOT NULL;
CREATE INDEX desktop_mid ON desktop_archive_data(chat_id,message_id,archived) WHERE message_id IS NOT NULL;
CREATE VIEW desktop_archive AS
    SELECT record_id,chat_id,channel,archived,ts,outgoing,sender_name,sender_id,system,kind,source_id,
           source,telegram_account,source_message_id,reply_to_message_id,edited,deleted,revision,
           media_kind,media_path,delivery_key,message_id,text_chars,
           CASE WHEN text_chars IS NOT NULL THEN coalesce(inline_text,json_extract(original(record_id),'$.text')) END AS text
    FROM desktop_archive_data;
-- One exact text receipt in the *active* owner archive. A duplicate key OR
-- message ID, even in a non-receipt row, invalidates the apparent ACK.
CREATE VIEW window_delivery AS
    SELECT a.record_id,a.chat_id,a.delivery_key,a.message_id,a.ts,a.payload_sha256
    FROM desktop_archive_data a WHERE a.receipt_envelope=1
      AND (SELECT count(*) FROM desktop_archive_data b WHERE b.chat_id=a.chat_id
           AND b.archived=0 AND b.delivery_key=a.delivery_key)=1
      AND (SELECT count(*) FROM desktop_archive_data b WHERE b.chat_id=a.chat_id
           AND b.archived=0 AND b.message_id=a.message_id)=1
      AND CASE WHEN NOT EXISTS(SELECT 1 FROM record r WHERE r.issue IS NOT NULL
                       AND r.path='memory/groups/'||a.chat_id||'.jsonl')
                   AND EXISTS(SELECT 1 FROM source s WHERE s.path='memory/groups/'||a.chat_id||'.jsonl'
                       AND s.issue IS NULL AND s.prefix_digest IS NOT NULL)
                THEN verify_journal(a.record_id) ELSE 0 END;
CREATE TABLE window_commitment(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, chat_id TEXT, source_run TEXT, source_call TEXT, owner_stamp TEXT,
    ingress_id TEXT, source_sha256 TEXT, accept_sha256 TEXT, report_required INTEGER);
CREATE INDEX window_origin ON window_commitment(chat_id,ingress_id);
CREATE INDEX window_run ON window_commitment(source_run);
CREATE TABLE window_report(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, chat_id TEXT, interim INTEGER, revision INTEGER, card_state TEXT,
    delivery_key TEXT, draft_sha256 TEXT, card_message_id TEXT);
CREATE INDEX window_report_card ON window_report(record_id);
CREATE INDEX window_report_key ON window_report(delivery_key);
-- An unknown marker may already have an archive receipt, e.g. after a crash.
-- Keep the saved card state independent. A ready/withdrawn draft cannot adopt
-- a stray same-key message; interim receipts never settle the final debt.
CREATE VIEW window_report_receipt AS
    SELECT r.*,CASE WHEN d.record_id IS NULL THEN 'unknown' ELSE 'accepted' END AS state,
           d.message_id,d.record_id AS receipt_record_id,d.ts AS accepted_at
    FROM window_report r LEFT JOIN window_delivery d
      ON r.card_state IN ('accepted','unknown') AND r.chat_id=d.chat_id
      AND r.delivery_key=d.delivery_key AND r.draft_sha256=d.payload_sha256
      AND (r.card_state='unknown' OR r.card_message_id=d.message_id)
      AND original(r.record_id) IS NOT NULL;
-- The coding_session call that accepted a linked root is NOT the subsequent
-- reply call. Use its explicit selection, never an approximate timestamp.
CREATE VIEW window_reply_receipt AS
    SELECT c.record_id,c.task_id,c.chat_id,c.source_run,i.call_id,i.record_id AS intent_record_id,
           b.record_id AS body_record_id,a.result_record_id,a.outcome,
           CASE WHEN d.record_id IS NULL THEN 'unknown' ELSE 'accepted' END AS state,
           d.record_id AS receipt_record_id,d.message_id,d.ts AS accepted_at
    FROM window_commitment c JOIN step i ON i.run_id=c.source_run AND i.kind='window_reply_intent'
      AND i.name='window-work-reply'
    JOIN attempt a ON a.run_id=i.run_id AND a.bucket=i.bucket AND a.call_id=i.call_id
      AND a.tool='reply' AND a.start_seq<i.seq
      AND (CASE WHEN c.task_id LIKE 'linked-%' THEN
             json_extract(original(a.record_id),'$.args.linked_task_id')=substr(c.task_id,8)
           ELSE c.source_call=i.call_id END)
    LEFT JOIN run_file b ON b.bucket=i.bucket AND b.run_id=i.run_id AND b.kind='result'
      AND b.body_path=i.body_path AND b.result_id=i.result_id
    LEFT JOIN window_delivery d ON d.chat_id=c.chat_id
      AND d.delivery_key='telegram-outbox:'||i.run_id||':tool:'||i.call_id
      AND a.result_kind='tool_result' AND a.outcome='ok' AND a.result_seq>i.seq
      AND b.record_id IS NOT NULL AND original(c.record_id) IS NOT NULL
      AND (SELECT count(*) FROM step x WHERE x.run_id=i.run_id AND x.call_id=i.call_id
           AND x.kind IN ('tool_started','window_reply_intent','tool_result','tool_failed',
                          'tool_completed','tool_uncertain_error','tool_reconciled'))=3
      AND window_match_reply(original(a.record_id),original(i.record_id),original(b.record_id),
                             original(a.result_record_id),c.task_id,c.source_sha256,c.accept_sha256,
                             d.delivery_key,d.payload_sha256);
CREATE TABLE private_desk(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    task_id TEXT, revision INTEGER, status TEXT, source_run TEXT, decision_run TEXT, claim_run TEXT,
    wait_for TEXT, due_epoch REAL, label TEXT, place_count INTEGER, updated_at TEXT);
'''

_WINDOW = re.compile(r'window(?:-[0-9a-f]{8})?')
_ARCHIVED = re.compile(r'(window-[0-9a-f]{8})-[0-9]{8}T[0-9]{6}Z')
_DESK = re.compile(r'case-desk-[0-9a-f]{32}')


def files(base: Path):
    root = base.absolute()
    for path in _paths(root, ['memory', 'groups', '*.jsonl']):
        yield path, 'jsonl'
    for path in _paths(root, ['memory', 'groups', 'archive', 'window-*.jsonl']):
        if _ARCHIVED.fullmatch(path.stem):
            yield path, 'jsonl'
    for path in _paths(root, ['memory', '.desk', 'case-desk-*', 'card.json']):
        if _DESK.fullmatch(path.parent.name):
            yield path, 'json'


def _address(value):
    # Unlike a linked seal, work_cases._digest ASCII-escapes Unicode slots.
    return _hash(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False))


def _desk(db, rid, wid, card):
    seal = card['state_sha256']
    c = card['continuity']
    run = c['source']['run_id']
    _require(card['schema'] == 'helene.work.desk.v1' and seal == _address(
        {k: v for k, v in card.items() if k != 'state_sha256'}) and card['id'] == wid
        == 'case-desk-' + _address(['desk', run, c['slot']])[:32]
        and c['personal'] is True and c['report_required'] is False, 'invalid private desk card')
    db.execute('INSERT INTO private_desk VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', _row(
        rid, wid, card['revision'], card['status'], run, c['decided_by'], c['claim'].get('run_id'),
        c['wait_for'], c['when'] or None, c['desk']['label'], len(c['desk']['places']), card['updated_at']))


def _mid(key):
    return 'helene-' + _hash(key)[:24]


def _envelope(room, row):
    # Match deskd.rooms.report_entry, including strict JSON booleans. A
    # malformed witness remains searchable as history, never as a receipt.
    key, stamp, audience = row.get('delivery_key'), row.get('timestamp'), row.get('source_audience')
    if not (isinstance(key, str) and key and row.get('message_id') == _mid(key)
            and row.get('outgoing') is True and isinstance(row.get('text'), str)
            and not row.get('system') and not row.get('deleted') and not row.get('edited')
            and row.get('media_path', '') == row.get('media_kind', '') == ''
            and audience == {'chat': room, 'is_dm': True, 'owner': True}
            and audience['is_dm'] is True and audience['owner'] is True
            and isinstance(stamp, str) and len(stamp) <= 48 and 'T' in stamp):
        return False
    try:
        return datetime.fromisoformat(stamp).tzinfo is not None
    except ValueError:
        return False


def index(db, record_id, relative, line, value):
    _require(isinstance(value, dict), 'invalid desktop record')
    path = Path(relative)
    if relative.startswith('memory/.desk/'):
        return _desk(db, record_id, path.parent.name, value)
    archived = _ARCHIVED.fullmatch(path.stem) if path.parent.name == 'archive' else None
    room = archived[1] if archived else path.stem
    local = bool(_WINDOW.fullmatch(room))
    channel = 'window' if local else value.get('source') or 'flat'
    valid = local and not archived and _envelope(room, value)
    fields = ('timestamp outgoing sender_name sender_id system kind source_id source telegram_account '
              'source_message_id reply_to_message_id edited deleted revision media_kind media_path delivery_key message_id')
    values = _row(record_id, room, channel, bool(archived), *(value.get(k) for k in fields.split()),
                  *_text(value.get('text')), _hash(value['text']) if valid else None, valid)
    db.execute(f"INSERT INTO desktop_archive_data VALUES({','.join('?' * len(values))})", values)


def _source(put, row, src, call, *, accept=None):
    room, ingress = src['chat_id'], src['ingress_id']
    suffix = '' if room == 'window' else '__to__' + re.escape(room)
    _require(_WINDOW.fullmatch(room) and src['scope'] == 'owner' and src['kind'] == 'chat_turn'
             and src['message_ids'] == [] and src['principal_id'] == 'unknown'
             and re.fullmatch(r'note:[0-9]{8}T[0-9]{12}Z' + suffix, ingress)
             and re.fullmatch('[0-9a-f]{64}', src['owner_stamp']), 'invalid window source')
    put('window_commitment', task_id=row['id'], chat_id=room, source_run=src['run_id'], source_call=call,
        owner_stamp=src['owner_stamp'], ingress_id=ingress, accept_sha256=accept,
        source_sha256=_digest({k: v for k, v in src.items() if k != 'call_id'}),
        report_required=row.get('continuity', {}).get('report_required', row.get('reporting_choice')))


def _marker(value):
    return isinstance(value, list) and len(value) == 5 and all(type(n) is int for n in value)


def _report(put, row, room, rev, interim, key, text, delivery):
    state = delivery['state']
    _require(isinstance(text, str) and text.strip() and '\0' not in text
             and len(text.encode('utf-16-le')) <= 7600, 'invalid window draft')
    mid = None
    if state == 'accepted':
        mid = _mid(key)
        _require(delivery['receipt'] == dict(chat_id=room, delivery_key=key, message_id=mid)
                 and 'archive_before' not in delivery, 'invalid window receipt')
    else:
        _require('receipt' not in delivery and (state != 'unknown' or _marker(delivery['archive_before'])),
                 'invalid window attempt')
    put('window_report', task_id=row['id'], chat_id=room, interim=interim, revision=rev,
        card_state=state, delivery_key=key, draft_sha256=_hash(text), card_message_id=mid)


def ordinary(put, row):
    """Called by activity_work, the sole reader of the shared TASK.md path."""
    c = row['continuity']
    src = c['source']
    room = src['chat_id']
    _require(row['id'] == 'case-' + _address([src['owner_stamp'], room, src['ingress_id'], c['slot']])[:32]
             and c.get('personal', False) is False, 'invalid window case identity')
    _source(put, row, src, src.get('call_id'), accept=c.get('accept_sha256'))
    notices = c.get('notices', {})
    entries = list(notices.items())
    if c['report']:
        entries.append((None, c['report']))
    for archived_key, report in entries:
        key = 'continuity-report:' + row['id']
        interim = 'notice_revision' in report
        rev = report.get('notice_revision')
        if interim:
            _require(type(rev) is int and 0 < rev <= row['revision'], 'invalid notice revision')
            key += ':notice:' + str(rev)
        state = report['state']
        filed = archived_key is not None
        _require(c['report_required'] is True and ((archived_key == key and interim) if filed else key not in notices),
                 'window report binding')
        if state in ('accepted', 'unknown'):
            _require(report.get('delivery_key') == key, 'window report key')
        else:
            _require('delivery_key' not in report, 'unexpected delivery key')
        if state == 'unknown':
            _require(not filed and row['status'] == 'verifying' and row['phase'] == 'deliver'
                     and not c['claim'], 'unexpected pending report')
        if state == 'accepted':
            _require(filed or (not interim and row['status'] == 'done' and row['phase'] == 'deliver'),
                     'unexpected acceptance')
        _report(put, row, room, rev, interim, key, report['text'], report)


def linked(put, row):
    current = row.get('report')
    if not current:
        _require(row.get('reporting_choice') is not True and not any('report_snapshot' in e for e in row['history']),
                 'missing window promise')
        return
    promise, addr = current['promise'], row['address']
    origin = row['history'][0]['origin']
    src = promise['source']
    room = src['chat_id']
    _require(row['reporting_choice'] is True and promise['schema'] == 'helene.linked-report.v1'
             and re.fullmatch('code-[a-f0-9]{8}', row['root_id']) and re.fullmatch('[a-f0-9]{64}', row['start_seal'])
             and origin['tool'] == 'coding_session'
             and promise['call_key'] == origin['call_key'] == _digest([origin['run_id'], origin['call_id']])
             and src['run_id'] == row['source_run'] and room == addr['chat'] == addr['delivery_chat']
             and addr['scope'] == 'owner' and addr['messages'] == [] and not addr['reply_to'],
             'invalid linked window promise')
    _source(put, row, src, origin['call_id'])
    # A blocker ACK resets the report snapshot to 'owed' in the SAME event.
    # The receipt belongs to the previous draft, not to the next decision.
    snapshots, receipts = {}, {}
    last = None
    for event in row['history']:
        if 'report_receipt' in event:
            rev = event['decision_revision']
            _require(event['action'] == 'report' and type(rev) is int and rev not in receipts
                     and last['decision_revision'] == rev and last['delivery']['state'] == 'unknown'
                     and _marker(last['delivery']['archive_before']) and 'receipt' not in last['delivery']
                     and 'report_snapshot' in event,
                     'unbound linked receipt')
            receipts[rev] = event['report_receipt']
        if 'report_snapshot' in event:
            last = event['report_snapshot']
            rev = last['decision_revision']
            _require(last['promise'] == promise, 'changed linked promise')
            if rev is None:
                _require(last == dict(promise=promise, decision_revision=None, delivery={'state': 'owed'}),
                         'invalid initial promise')
            else:
                _require(type(rev) is int and 0 < rev <= event['revision'], 'linked report revision')
                _require(last['text'] == row['history'][rev - 1]['report_snapshot']['text'], 'changed linked draft')
                snapshots[rev] = last
    _require(last == current, 'changed linked report')
    for rev, snap in snapshots.items():
        decision = row['history'][rev - 1]
        origin = decision['origin']
        call = row['calls'][origin['call_key']]
        text = snap['text']
        key = 'forge-report:' + _digest([row['root_id'], row['start_seal'], promise, rev, text])
        _require(decision['action'] in ('finish', 'drop', 'block') and decision['report_required'] is True
                 and decision['report_snapshot']['decision_revision'] == rev and origin['tool'] == 'coding_session'
                 and origin['call_key'] == _digest([origin['run_id'], origin['call_id']])
                 and call['origin'] == origin and call['receipt']['report_key'] == decision['report_key'] == key
                 and call['receipt']['id'] == row['id'] and call['receipt']['root_id'] == row['root_id']
                 and call['receipt']['action'] == decision['action'] and call['receipt']['revision'] == rev,
                 'invalid linked decision')
        interim = decision['action'] == 'block'
        delivery = snap['delivery']
        if rev in receipts:
            ack = dict(state='accepted', receipt=receipts[rev])
            _require((interim and delivery['state'] == 'unknown' and snap != current)
                     or (not interim and delivery == ack and snap == current), 'invalid linked ACK')
            delivery = ack
        else:
            _require(snap == current and delivery['state'] in ('ready', 'unknown'), 'missing linked ACK')
        _report(put, row, room, rev, interim, key, text, delivery)


def _match_reply(start_raw, intent_raw, body, result_raw, tid, source_sha, accept_sha, key, payload_sha):
    """Validate the guarded, possibly non-inline ResultRef, not the proposed text."""
    try:
        start, intent, result = map(_strict_json_loads, (start_raw, intent_raw, result_raw))
        ref = intent['result']
        if (not isinstance(body, str) or ref['schema'] != 'praxis.result-ref.v1'
                or not re.fullmatch('result-[0-9]{4,}', ref['result_id'])
                or ref['path'] != 'results/' + ref['result_id'][7:] + '-window-work-reply.log'
                or ref['sha256'] != _hash(body) or ref['size'] != len(body.encode())):
            return False
        proof = _strict_json_loads(body)
        rid, cid = intent['run_id'], intent['call_id']
        if not (start['run_id'] == result['run_id'] == ref['run_id'] == rid and result['name'] == 'reply'
                and start['call_id'] == result['call_id'] == cid and result['metadata']['outcome'] == 'ok'
                and start['side_effect'] is True and start['idempotent'] is True
                and start['idempotency_key'] == proof['key'] == key == f'telegram-outbox:{rid}:tool:{cid}'
                and _marker(proof['archive_before']) and _digest(proof['source']) == source_sha
                and proof['room'] == proof['source']['chat_id'] and _hash(proof['text']) == payload_sha):
            return False
        args = start['args']
        if tid.startswith('linked-'):
            return args.get('commitment') is None and proof['work_id'] == args['linked_task_id'] == tid[7:]
        choice = {k: v for k, v in args['commitment'].items() if v is not None}
        return (args.get('linked_task_id') is None and proof['work_id'] == tid
                and _address(['accept', choice]) == accept_sha)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def register(db):
    db.create_function('window_match_reply', 9, _match_reply, deterministic=True)
