"""Activity 5: historical evidence, not the current conversation or proof of delivery.

One row per physical observation. In particular, archive and Life are distinct
witnesses, and a hot turn and its summary can coexist during an archive retry.
References are as written; no promotion of a claim, replay or revision election.
The worker imports only stdlib. Sources are supplied by the RAM indexer; only
files() touches the filesystem. Use the views, not *_data, for complete texts.
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import json
from pathlib import Path
import re
import sqlite3
import stat


SCHEMA = """
CREATE TABLE life_data(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    event_id TEXT, chat_id TEXT, message_id INTEGER, kind TEXT, actor TEXT, direction TEXT,
    ts TEXT, source TEXT, source_id TEXT, peer_id TEXT, revision TEXT, revision_order INTEGER,
    observed_at TEXT, time_quality TEXT, run_id TEXT, text_chars INTEGER, inline_text TEXT);
CREATE INDEX life_event ON life_data(event_id);
CREATE INDEX life_run ON life_data(run_id) WHERE run_id IS NOT NULL;
CREATE INDEX life_chat ON life_data(chat_id,ts);
CREATE INDEX life_message ON life_data(peer_id,message_id) WHERE message_id IS NOT NULL;
CREATE VIEW life AS SELECT record_id,event_id,chat_id,message_id,kind,actor,direction,ts,
    source,source_id,peer_id,revision,revision_order,observed_at,time_quality,run_id,text_chars,
    CASE WHEN text_chars IS NOT NULL THEN
        coalesce(inline_text,json_extract(original(record_id),'$.text')) END AS text
    FROM life_data;
CREATE TABLE life_place(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    chat_id TEXT, place TEXT, PRIMARY KEY(record_id,chat_id)) WITHOUT ROWID;
CREATE INDEX life_place_chat ON life_place(chat_id);
CREATE TABLE telegram_archive_data(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    peer_id TEXT, topic_id INTEGER, message_id INTEGER, kind TEXT, origin TEXT,
    sender_id INTEGER, sender_name TEXT, outgoing INTEGER, reply_to_message_id INTEGER,
    ts TEXT, edited_at TEXT, deleted_at TEXT, revision TEXT, revision_order INTEGER,
    life_source_id TEXT, title TEXT, media TEXT, text_chars INTEGER, inline_text TEXT);
CREATE INDEX telegram_message ON telegram_archive_data(peer_id,message_id);
CREATE INDEX telegram_reply ON telegram_archive_data(peer_id,reply_to_message_id)
    WHERE reply_to_message_id IS NOT NULL;
CREATE VIEW telegram_archive AS SELECT record_id,peer_id,topic_id,message_id,kind,origin,
    sender_id,sender_name,outgoing,reply_to_message_id,ts,edited_at,deleted_at,revision,
    revision_order,life_source_id,title,media,text_chars,
    CASE WHEN text_chars IS NOT NULL THEN
        coalesce(inline_text,json_extract(original(record_id),'$.text')) END AS text
    FROM telegram_archive_data;
CREATE TABLE document_data(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    kind TEXT, doc_id TEXT, chat_id TEXT, ts TEXT, reported_status TEXT,
    text_chars INTEGER, inline_text TEXT);
CREATE INDEX document_id ON document_data(doc_id);
CREATE INDEX document_kind ON document_data(kind,chat_id);
CREATE VIEW document AS SELECT record_id,kind,doc_id,chat_id,ts,reported_status,text_chars,
    coalesce(inline_text,original(record_id)) AS text FROM document_data;
CREATE TABLE life_ref(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    field TEXT, position INTEGER, target_id TEXT,
    PRIMARY KEY(record_id,field,position)) WITHOUT ROWID;
CREATE INDEX life_ref_target ON life_ref(target_id);
CREATE TABLE note_event(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    event_id TEXT, note_id TEXT, event_type TEXT, ts TEXT, kind TEXT, scope TEXT,
    chat_id TEXT, message_id INTEGER, run_id TEXT, source_ref TEXT, text TEXT, reason TEXT);
CREATE INDEX note_event_id ON note_event(note_id);
CREATE TABLE lived_turn(
    record_id INTEGER PRIMARY KEY REFERENCES record(id) ON DELETE CASCADE,
    bucket TEXT, event_id TEXT, ts TEXT, kind TEXT, chat_id TEXT, scope TEXT, run_id TEXT,
    reported_delivery TEXT, held TEXT, title TEXT, reason TEXT, input_gist TEXT,
    authored_output TEXT, note TEXT, archived_summary TEXT, archived_line TEXT);
CREATE INDEX lived_turn_run ON lived_turn(run_id);
CREATE INDEX lived_turn_chat ON lived_turn(chat_id,ts);
CREATE TABLE mail_data(
    record_id INTEGER REFERENCES record(id) ON DELETE CASCADE,
    mail_hash TEXT, msg_id TEXT, sender TEXT, subject TEXT, date TEXT, added TEXT,
    reported_status TEXT, body_truncated INTEGER, body_chars INTEGER,
    inline_body TEXT, inline_draft TEXT, PRIMARY KEY(record_id,mail_hash)) WITHOUT ROWID;
CREATE VIEW mail AS SELECT record_id,mail_hash,msg_id,sender,subject,date,added,
    reported_status,body_truncated,body_chars,
    coalesce(inline_body,(SELECT json_extract(value,'$.body') FROM json_each(original(record_id))
        WHERE key=mail_hash)) AS body,
    coalesce(inline_draft,(SELECT json_extract(value,'$.draft') FROM json_each(original(record_id))
        WHERE key=mail_hash)) AS draft FROM mail_data;
"""

# Exact source families; do not recursively enumerate the profile or its state.
_MARKDOWN = {'people': 'dossier', 'rooms': 'room', 'journal': 'journal', 'notes': 'note',
             'dialogues': 'dialogue', '.summaries': 'summary', '.scratch': 'scratch'}
_LIFE_DOCS = {'compacts': 'compact', 'episodes': 'episode', 'claims': 'claim',
              'patches': 'memory-patch', 'reflections': 'reflection-run'}
_SOURCES = {
    'jsonl': ('life/events/*.jsonl', 'groups/*/archive.jsonl', 'notes/events.jsonl',
              '.state/turns.jsonl', '.state/turns.quarantine-*.jsonl',
              'self/turns-*.jsonl', 'self/rooms/*/turns-*.jsonl'),
    'json': ('life/places.json', 'mailbox.json'),
    'text': ('home.md', 'graph.md', 'reflections.md', '.buffers/*.json',
             *(f'{folder}/*.md' for folder in _MARKDOWN),
             'life/compacts/*/*.md', 'life/compacts/_history/*/*.md', 'life/episodes/*/*.md',
             'life/claims/*.md', 'life/patches/*.md', 'life/reflections/*.md',
             'life/archive-repair/*/*.md', 'life/archive-repair/*/*.json'),
}


def _paths(path, parts, *, wildcard=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('link in activity source')
    if not parts:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('expected regular activity source')
        yield path
        return
    if not stat.S_ISDIR(info.st_mode):
        if wildcard and stat.S_ISREG(info.st_mode):
            return  # files alongside place directories (e.g. groups/MAP.md)
        raise NotADirectoryError(path)
    part = parts[0]
    if '*' in part:
        for child in sorted(path.iterdir()):
            if fnmatch.fnmatchcase(child.name, part):
                yield from _paths(child, parts[1:], wildcard=True)
    else:
        yield from _paths(path / part, parts[1:])


def files(base: Path):
    for fmt, patterns in _SOURCES.items():
        for pattern in patterns:
            for path in _paths(base.absolute(), ['memory', *pattern.split('/')]):
                yield path, fmt


def _required(row, field):
    val = row.get(field)
    if not isinstance(val, str) or not val:
        raise ValueError(f'missing or malformed {field}')
    return val


def _mapping(value):
    if not isinstance(value, dict):
        raise ValueError('expected object')
    return value


def _row(*values):
    for v in values:
        if isinstance(v, (list, dict)) or isinstance(v, int) and not -(2**63) <= v < 2**63:
            raise ValueError('expected SQLite scalar')
    return values


def _text(value):
    if value is None:
        return None, None
    if not isinstance(value, str):
        raise ValueError('expected text')
    # Cache small texts for SQL LIKE / instr; never store a misleading prefix.
    return len(value), value if len(value) <= 24_000 else None


def _refs(record_id, data, fields):
    rows = []
    for field in fields:
        refs = data.get(field, [])
        if not isinstance(refs, list) or not all(isinstance(s, str) for s in refs):
            raise ValueError(f'invalid {field}')
        rows.extend((record_id, field, i, s) for i, s in enumerate(refs))
    return rows


def _life(db, rid, row):
    meta = _mapping(row.get('meta', {}))
    kind = _required(row, 'kind')
    chat, source, sid = row.get('chat_id'), row.get('source'), row.get('source_id')
    peer = mid = revision = None
    # Mirror memory_provenance.telegram_revision: bare numbers in old fixtures
    # are not proved native IDs, and a topic shares the peer's ID namespace.
    if kind == 'conversation_message' and str(source).casefold() == 'telegram' and chat:
        match = re.fullmatch(r'(\d+)(?::(edit|delete)(?::.*)?)?', str(sid or ''))
        if match and (match[2] or row.get('dedupe_key') or 'is_dm' in meta or 'time_quality' in meta):
            peer, mid = str(chat).partition('__topic__')[0], int(match[1])
            revision = match[2] or 'original'
    refs = _refs(rid, row, ('refs',))
    db.execute('INSERT INTO life_data VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', _row(
        rid, _required(row, 'id'), chat, mid, kind, row.get('actor'), row.get('direction'),
        row.get('ts'), source, sid, peer, revision, meta.get('revision_order'),
        meta.get('observed_at'), meta.get('time_quality'), meta.get('run_id'), *_text(row.get('text'))))
    if refs:
        db.executemany('INSERT INTO life_ref VALUES(?,?,?,?)', refs)


def _telegram(db, rid, row):
    kind = _required(row, 'kind')
    mid, peer = row.get('message_id'), row.get('peer_id')
    if not peer or kind not in ('topic', 'message', 'deletion'):
        raise ValueError('invalid group archive envelope')
    if (kind != 'topic' or mid is not None) and (type(mid) is not int or mid <= 0):
        raise ValueError('invalid group message id')
    sid = _mapping(row.get('life_source', {})).get('source_id')
    revision = None
    if kind == 'message':
        # forks_archive.is_revision: NewMessage can already have an edit date.
        stamped_original = row.get('origin') == 'live' and str(sid) == str(mid)
        revision = 'edit' if row.get('edited_at') and not stamped_original else 'original'
    elif kind == 'deletion':
        revision = 'delete'
    db.execute('INSERT INTO telegram_archive_data VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', _row(
        rid, peer, row.get('topic_id'), mid, kind, row.get('origin'), row.get('sender_id'),
        row.get('sender_name'), row.get('outgoing'), row.get('reply_to_message_id'),
        row.get('timestamp'), row.get('edited_at'), row.get('deleted_at'), revision,
        row.get('revision_order'), sid, row.get('title', row.get('topic_title')), row.get('media'),
        *_text(row.get('text'))))


def _document(db, rid, relative, text):
    _, folder, *tail = relative.split('/')
    stem = Path(relative).stem
    meta = {}
    if relative.startswith('memory/life/archive-repair/'):
        # Maintenance model output, not Praxis's compact. A receipt embeds
        # historical archive rows; keep it separate rather than counting twice.
        kind = 'archive_recap'
        if relative.endswith('.json'):
            kind = 'archive_receipt'
            receipt = _mapping(json.loads(text))
            meta = {'id': _required(receipt, 'selection'),
                    'chat_id': _mapping(receipt.get('payload')).get('chat')}
    elif folder == 'life':
        kind = _LIFE_DOCS[tail[0]]
        header = text.partition('\n')[0].strip()
        if header.startswith('<!-- praxis-'):
            match = re.fullmatch(r'<!--\s*praxis-' + kind + r':\s*(\{.*\})\s*-->', header)
            if not match:
                raise ValueError('invalid Life document header')
            meta = _mapping(json.loads(match[1]))
        if tail[0:2] == ['compacts', '_history']:
            kind = 'compact_history'
    elif folder == '.buffers':
        kind = 'buffer'
        # The old buffer is a string array, NOT a sequence of proved speakers.
        lines = json.loads(text)
        if not isinstance(lines, list) or not all(isinstance(s, str) for s in lines):
            raise ValueError('invalid legacy buffer')
    else:
        kind = _MARKDOWN.get(folder, stem)
    refs = _refs(rid, meta, ('source_event_ids', 'source_compact_ids', 'evidence_ids',
                             'source_ids', 'claim_ids', 'contradicts'))
    if meta.get('compact_id'):
        refs.append((rid, 'compact_id', 0, _required(meta, 'compact_id')))
    db.execute('INSERT INTO document_data VALUES(?,?,?,?,?,?,?,?)', _row(
        rid, kind, meta.get('id', stem), meta.get('chat_id'),
        meta.get('created_at', meta.get('updated_at')), meta.get('status'), *_text(text)))
    if refs:
        db.executemany('INSERT INTO life_ref VALUES(?,?,?,?)', refs)


def _turn(db, rid, relative, row):
    archived = relative.startswith('memory/self/')
    if archived:
        bucket = 'archive'
        info = _mapping(row.get('meta'))
        origin = _mapping(info.get('origin', {}))
        ts, kind = _required(row, 'ts'), info.get('turn_kind')
        chat, scope = info.get('chat_id', origin.get('chat_id')), origin.get('scope')
    else:
        bucket = 'hot' if relative.endswith('/turns.jsonl') else 'quarantine'
        info = row
        if type(row.get('ts')) not in (int, float):
            raise ValueError('invalid turn timestamp')
        try:
            ts = dt.datetime.fromtimestamp(row['ts'], dt.timezone.utc).isoformat().replace('+00:00', 'Z')
        except (OverflowError, OSError) as exc:
            raise ValueError('invalid turn timestamp') from exc
        kind, chat, scope = row.get('kind'), row.get('chat_id'), row.get('scope')
    db.execute('INSERT INTO lived_turn VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', _row(
        rid, bucket, row.get('event_id'), ts, kind, chat, scope, info.get('run_id'),
        info.get('delivery'), info.get('status' if archived else 'held'), info.get('title'),
        info.get('reason' if archived else 'why'), row.get('in'), row.get('out'), row.get('note'),
        info.get('summary') if archived else None, row.get('text') if archived else None))


def index(db: sqlite3.Connection, record_id: int, relative: str, line: int, value):
    """Normalize a single unfiltered record in the caller's transaction."""
    if relative.endswith('.md') or relative.startswith(('memory/.buffers/', 'memory/life/archive-repair/')):
        if not isinstance(value, str):
            raise ValueError('expected document text')
        return _document(db, record_id, relative, value)
    row = _mapping(value)
    if relative.startswith('memory/life/events/'):
        _life(db, record_id, row)
    elif relative.startswith('memory/groups/'):
        _telegram(db, record_id, row)
    elif relative.startswith(('memory/self/', 'memory/.state/turns')):
        _turn(db, record_id, relative, row)
    elif relative == 'memory/life/places.json':
        if not all(isinstance(v, str) for v in row.values()):
            raise ValueError('invalid Life place binding')
        db.executemany('INSERT INTO life_place VALUES(?,?,?)',
                       ((record_id, key, place) for key, place in row.items()))
    elif relative == 'memory/notes/events.jsonl':
        db.execute('INSERT INTO note_event VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', _row(
            record_id, row.get('event_id'), _required(row, 'note_id'), _required(row, 'event_type'),
            row.get('ts'), row.get('kind'), row.get('scope'), row.get('chat_id'), row.get('message_id'),
            row.get('run_id'), row.get('source_ref'), row.get('text'), row.get('reason')))
    elif relative == 'memory/mailbox.json':
        rows = []
        for key, item in row.items():
            msg = _mapping(item)
            rows.append(_row(record_id, key, msg.get('msg_id'), msg.get('from'), msg.get('subject'),
                             msg.get('date'), msg.get('added'), msg.get('status'),
                             msg.get('body_truncated'), msg.get('body_chars'),
                             _text(msg.get('body'))[1], _text(msg.get('draft'))[1]))
        db.executemany('INSERT INTO mail_data VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    else:
        raise ValueError('unknown Life source')
