"""Explicit word search from a private run. Never pass a chat chosen by a caller.

The history postings already have one origin for each physical conversation.
Merge their bounded seeks, not the raw archives or previously rendered prompts.
The caller has verified the actual run AND delivery channel, as for private runs.
"""
from __future__ import annotations

import hashlib
import json
import re

import forks_archive
import forks_history as history


_CHAT = re.compile(r'(?:[1-9][0-9]*|-[1-9][0-9]*(?:__topic__[1-9][0-9]*)?)')


def _open(store, chats, address, version):
    if not address.startswith('life:'):
        return None
    row = store.db.execute('SELECT place,chat FROM history_item WHERE eid=? AND version=?',
                           (address[5:], version)).fetchone()
    if not row or row[1] not in chats:
        return None
    place, chat = row
    if chat.startswith('-'):
        forks_archive.check(store, chat.partition('__topic__')[0])
    view = history.View(chat, place, (chat,), (), {})
    return history.open_source(store, view, address, version)


def navigate(store, *, action, query, address, version, mode, limit, offset, link_version):
    if mode == 'vector' or action not in ('status', 'open', 'search', 'replies'):
        return dict(ok=False, reason='places_word_search_open_replies_status_only')
    words = history._words(query) if action == 'search' else set()
    if action == 'search' and not 1 <= len(words) <= 32:
        return dict(ok=False, reason='places_requires_1_to_32_words')
    with store.lock:
        store.check()
        db = store.db
        pending = 'SELECT 1 FROM archive_receipt INDEXED BY archive_replay WHERE pending=1 AND revision=1'
        if action in ('search', 'status') and db.execute(pending + ' LIMIT 1').fetchone():
            return dict(ok=False, reason='places_archive_revisions_pending_retry_after_reconciliation')
        origins = [tuple(row) for row in db.execute(
            'SELECT origin,chat,events,current,indexed,searchable FROM history_stats ORDER BY origin')
            if _CHAT.fullmatch(row[1])]
        chats = {r[1] for r in origins}
        coverage = dict(scope='indexed_current_life_in_numeric_chats_including_legacy', partial=True, conversations=len(chats),
                        current=sum(r[3] for r in origins), indexed=sum(r[4] for r in origins),
                        searchable=sum(r[5] for r in origins), order='newest_indexed_first',
                        excludes='archive-only, deleted, superseded, unindexable, non-chat sources; not all memory')
        if len(chats) <= 10:
            coverage['chats'] = sorted(chats)
        if action == 'status':
            return dict(coverage=coverage, results=[])
        if action in ('open', 'replies'):
            seed = _open(store, chats, address, version)
            if not seed:
                return dict(ok=False, reason='source_missing_changed_or_withdrawn')
            peer = seed['chat'].partition('__topic__')[0]
            if db.execute(pending + ' AND peer=? LIMIT 1', (peer,)).fetchone():
                return dict(ok=False, reason='places_archive_revisions_pending_retry_after_reconciliation')
            if action == 'open':
                return dict(coverage=coverage, results=[seed])
            coverage = dict(scope='group_archive_reply_ids', chat=seed['chat'], partial=True,
                            order='newest_indexed_first',
                            caution='reply_id_match: number only; target peer or topic attachment uncertain. Not an edit.',
                            excludes='other chats, unconfirmed pairs, some legacy and backfilled edits')
            origins = [r for r in origins if r[1] == seed['chat']]
        # Bind a page to both the journal cut and the observed archive cut.
        # Rebuild, changed winner or a newly confirmed reply invalidates it.
        cut = [store.incarnation, origins, action, sorted(words), address, version]
        if action == 'replies':
            head = db.execute('SELECT size FROM archive_head WHERE peer=?', (peer,)).fetchone()
            cut.append(head[0] if head else None)

        def cursor(seq, ordinal):
            raw = json.dumps([cut, seq, ordinal], separators=(',', ':')).encode()
            return str(seq) + ':' + hashlib.sha256(raw).hexdigest()

        before = 2**63 - 1
        if offset:
            token = link_version.split(':', 1)[0]
            if not token.isdecimal() or len(token) > 19 or link_version != cursor(int(token), offset):
                return dict(ok=False, reason='places_changed_restart_search')
            before = int(token)
        if action == 'replies':
            import forks_trail
            found = forks_trail.replies(store, seed, before=before, take=limit+1)
            if found is None:
                return dict(ok=False, reason='direct_reply_evidence_unavailable', coverage=coverage)
        else:
            coverage['match'] = 'literal_word_or'
            keys = history._seek(db, [r[0] for r in origins], words, before, limit+1)
            found = []
            for seq in keys:
                eid, digest = db.execute('SELECT eid,version FROM history_item WHERE seq=?', (seq,)).fetchone()
                hit = _open(store, chats, 'life:' + eid, digest)
                if not hit or not words.intersection(history._words(hit['text'])):
                    raise RuntimeError('place hit does not match current original')
                found.append((seq, hit))
        more = len(found) > limit
        return dict(results=[hit for _, hit in found[:limit]], coverage=coverage, mode='fts',
                    next_offset=offset+limit if more else None,
                    link_version=cursor(found[limit-1][0], offset+limit) if more else '')
