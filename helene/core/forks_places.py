"""Explicit word search from a private run. Never pass a chat chosen by a caller.

The history postings already have one origin for each physical conversation.
Merge their bounded seeks, not the raw archives or previously rendered prompts.
The caller has verified the actual run AND delivery channel, as for private runs.
"""
from __future__ import annotations
import frame_language

from contextlib import ExitStack, contextmanager
import hashlib
import json
import re

import forks_archive
import forks_history as history


_CHAT = re.compile(r'(?:[1-9][0-9]*|-[1-9][0-9]*(?:__topic__[1-9][0-9]*)?)')


@contextmanager
def _desk_cut(store, account, owner, action, words, address, version):
    """Select only origins with an indexed candidate, then recheck the
    current original in that account's mirror. The live Rooms lock is
    reentrant across topics. Take it before Store and keep it through proof.
    A stale shortlist can miss an append, never authorize one.
    """
    import forks_botapi
    import memory_life as life
    if not account or not owner or life.botapi_archive_guard is None:
        yield {}
        return
    with store.lock:
        store.check()
        db = store.db
        candidates = set()
        if action in ('open', 'replies'):
            row = db.execute('SELECT chat FROM history_item WHERE eid=? AND version=?',
                             (address.removeprefix('life:'), version)).fetchone()
            if row and _CHAT.fullmatch(row[0]):
                candidates.add(row[0])
        else:
            for origin, chat in db.execute("""SELECT origin,chat FROM history_stats s
                    WHERE EXISTS (SELECT 1 FROM ev WHERE place=s.place AND peer GLOB 'botapi:*')"""):
                if _CHAT.fullmatch(chat) and (action == 'status' or history._seek(
                        db, [origin], words, 2**63-1, 1)):
                    candidates.add(chat)
    with ExitStack() as stack:
        guards = {}
        for chat in sorted(candidates):
            revisions = stack.enter_context(life._group_archive(chat, account))
            if revisions is not None and revisions.get('owner_id') == owner:
                guards[chat] = revisions
        with store.lock:
            store.check()
            allowed = {}
            for chat, revisions in guards.items():
                # A scope may include sibling aliases. Quote only those whose
                # own guard is also held, under their original physical key.
                items = forks_botapi.history_ids(store, chat, account, revisions)
                own = frozenset(r[0] for r in db.execute('''SELECT h.eid FROM json_each(?) j
                    CROSS JOIN history_item h ON h.eid=j.value AND h.chat=?''',
                    (history._pack(items), chat)))
                if own:
                    allowed[chat] = own
            yield allowed


def _open(store, chats, address, version, desk):
    if not address.startswith('life:'):
        return None
    row = store.db.execute('SELECT place,chat FROM history_item WHERE eid=? AND version=?',
                           (address[5:], version)).fetchone()
    if not row or row[1] not in chats:
        return None
    place, chat = row
    if chat.startswith('-'):
        forks_archive.check(store, chat.partition('__topic__')[0])
    view = history.View(chat, place, (chat,), (), {}, desk.get(chat))
    return history.open_source(store, view, address, version)


@frame_language.pinned
def navigate(store, *, action, query, address, version, mode, limit, offset, link_version,
             account='', owner=''):
    if mode == 'vector' or action not in ('status', 'open', 'search', 'replies'):
        return dict(ok=False, reason='places_word_search_open_replies_status_only')
    words = history._words(query) if action == 'search' else set()
    if action == 'search' and not 1 <= len(words) <= 32:
        return dict(ok=False, reason='places_requires_1_to_32_words')
    with _desk_cut(store, account, owner, action, words, address, version) as desk, store.lock:
        store.check()
        db = store.db
        pending = 'SELECT 1 FROM archive_receipt INDEXED BY archive_replay WHERE pending=1 AND revision=1'
        if action in ('search', 'status') and db.execute(pending + ' LIMIT 1').fetchone():
            return dict(ok=False, reason='places_archive_revisions_pending_retry_after_reconciliation')
        # Unscoped postings cannot release any mutable Room original.
        origins = [tuple(row) for row in db.execute('''
            SELECT origin,chat,events,current,indexed,searchable FROM history_stats s
            WHERE NOT EXISTS (SELECT 1 FROM ev WHERE place=s.place AND peer GLOB 'botapi:*')
            ORDER BY origin''')
            if _CHAT.fullmatch(row[1])]
        chats = {r[1] for r in origins} | set(desk)
        verified = frozenset(eid for ids in desk.values() for eid in ids)
        searchable = sum(bool(history._words(json.loads(r[0])['text'])) for r in db.execute(
            'SELECT body FROM ev WHERE id IN (SELECT value FROM json_each(?))', (history._pack(verified),))) if verified else 0
        coverage = dict(scope='indexed_current_life_in_numeric_chats_including_legacy', partial=True, conversations=len(chats),
                        current=sum(r[3] for r in origins)+len(verified), indexed=sum(r[4] for r in origins)+len(verified),
                        searchable=sum(r[5] for r in origins)+searchable, order='newest_indexed_first',
                        excludes=frame_language.text('life.places_scope'), botapi='verified_candidate_chats_only' if account else 'requires_live_account')
        if len(chats) <= 10:
            coverage['chats'] = sorted(chats)
        if action == 'status':
            return dict(coverage=coverage, results=[])
        if action in ('open', 'replies'):
            seed = _open(store, chats, address, version, desk)
            if not seed:
                return dict(ok=False, reason='source_missing_changed_or_withdrawn')
            peer = seed['chat'].partition('__topic__')[0]
            if db.execute(pending + ' AND peer=? LIMIT 1', (peer,)).fetchone():
                return dict(ok=False, reason='places_archive_revisions_pending_retry_after_reconciliation')
            if action == 'open':
                return dict(coverage=coverage, results=[seed])
            coverage = dict(scope='group_archive_reply_ids', chat=seed['chat'], partial=True,
                            order='newest_indexed_first',
                            caution=frame_language.text('life.reply'),
                            excludes=frame_language.text('life.replies_scope'))
            origins = [r for r in origins if r[1] == seed['chat']]
        # Bind a page to both the journal cut and the observed archive cut.
        # Rebuild, changed winner or a newly confirmed reply invalidates it.
        cut = [store.incarnation, origins, action, sorted(words), address, version, account, sorted(verified)]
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
            if verified:
                keys.extend(history._eligible_seek(db, verified, words, before, limit+1))
                keys = sorted(keys, reverse=True)[:limit+1]
            found = []
            for seq in keys:
                eid, digest = db.execute('SELECT eid,version FROM history_item WHERE seq=?', (seq,)).fetchone()
                hit = _open(store, chats, 'life:' + eid, digest, desk)
                if not hit or not words.intersection(history._words(hit['text'])):
                    raise RuntimeError('place hit does not match current original')
                found.append((seq, hit))
        more = len(found) > limit
        return dict(results=[hit for _, hit in found[:limit]], coverage=coverage, mode='fts',
                    next_offset=offset+limit if more else None,
                    link_version=cursor(found[limit-1][0], offset+limit) if more else '')
