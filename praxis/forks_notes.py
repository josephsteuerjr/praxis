"""Private manual lookup in the authored ledger. Never feed automatic recall.

This small ledger is read explicitly, not copied into a cross-room SQL index.
Apply the manage_notes read scope before matching; a note is never a run grant.
"""
from hashlib import sha256
import json

import authored_notes
from core.secrets import credential_floor
from forks_legacy import _original
from forks_runtime import unique


_SOURCE = 'memory/notes/events.jsonl'


def _events(raw):
    for line in raw.splitlines():
        if not line.strip():
            continue
        event = json.loads(line.decode(), object_pairs_hook=unique)
        if (not isinstance(event, dict) or event.get('schema') != authored_notes.SCHEMA
                or not authored_notes._NOTE_ID_RE.fullmatch(str(event.get('note_id', '')))
                or event.get('event_type') not in ('written', 'closed')):
            raise ValueError('invalid authored note')
        if event['event_type'] == 'written' and (event.get('scope') not in authored_notes.SCOPES
                                                or not isinstance(event.get('text'), str)):
            raise ValueError('invalid note or scope')
        yield event


def _hit(row):
    data = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if credential_floor(data) or '\0' in row['text']:
        return None
    return dict(address='note:' + row['id'], version=sha256(data.encode()).hexdigest(),
                source=_SOURCE, note_id=row['id'], scope=row['scope'], kind=row['kind'],
                status=row['status'], created_at=row['created_at'], updated_at=row['updated_at'],
                text=row['text'])


def navigate(store, current, *, action, query, address, version, mode, limit, offset, link_version):
    if mode == 'vector' or action not in ('search', 'open'):
        return dict(ok=False, reason='notes_literal_search_or_open_only')
    store.check()
    try:
        raw = _original(store, _SOURCE)
    except FileNotFoundError:
        return dict(ok=False, reason='notes_ledger_missing')
    rows = authored_notes.AuthoredNoteLedger.states_from(_events(raw))
    coverage = dict(scope='authored_notes_global_or_current_chat_or_run', partial=True,
                    match='literal_substring_casefold', source=_SOURCE,
                    includes='current original text, open and closed; not close reasons or earlier versions')
    results = []
    term = query.strip().casefold()
    for row in rows.values():
        if not (row['scope'] == 'global' or
                (row['scope'] == 'chat' and row['chat_id'] and row['chat_id'] == current.origin_chat_id) or
                (row['scope'] == 'run' and row['run_id'] and row['run_id'] == current.run_id)):
            continue
        if action == 'open':
            if 'note:' + row['id'] != address:
                continue
            hit = _hit(row)
            if hit and hit['version'] == version:
                return dict(results=[hit], coverage=coverage)
            break
        if term in row['text'].casefold() and (hit := _hit(row)):
            results.append(hit)
    if action == 'open':
        return dict(ok=False, reason='note_missing_or_changed_repeat_search')
    results.sort(key=lambda hit: (hit['updated_at'], hit['address']), reverse=True)
    cut = json.dumps([term, [(hit['address'], hit['version']) for hit in results]])
    stamp = sha256(cut.encode()).hexdigest()
    if offset and link_version != stamp:
        return dict(ok=False, reason='notes_changed_restart_search')
    end = offset + limit
    return dict(results=results[offset:end], coverage=coverage, mode='literal',
                link_version=stamp, next_offset=end if end < len(results) else None)
