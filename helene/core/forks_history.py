"""Manual browsing and full-text search over Life, including the cold side of every fold.

The admission transaction owns both election and posting deltas. Postings
are per original conversation key, not just per historical place: a later
Telegram scope may be narrower. Exact word OR, newest admission first. The
B-tree permits a bounded seek for even a ubiquitous word without ranking
other rooms, walking an OFFSET or merging historical FTS segments on edit.
Only a verified current original can supply an answer, never the index.
"""
from __future__ import annotations
import frame_language

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import heapq
import json
import re

from core.secrets import credential_floor
import memory_provenance as proof

_WORD = re.compile(r'[^\W_]+')
_COUNTS = ('events', 'current', 'indexed', 'searchable')


def init(db):
    db.execute('''CREATE TABLE IF NOT EXISTS history_stats(
        origin INTEGER PRIMARY KEY, place TEXT NOT NULL, chat TEXT NOT NULL,
        events INTEGER NOT NULL, current INTEGER NOT NULL,
        indexed INTEGER NOT NULL, searchable INTEGER NOT NULL, UNIQUE(place,chat))''')
    db.execute('''CREATE TABLE IF NOT EXISTS history_item(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, eid TEXT NOT NULL UNIQUE,
        place TEXT NOT NULL, chat TEXT NOT NULL, version TEXT NOT NULL)''')
    db.execute('CREATE INDEX IF NOT EXISTS history_browse ON history_item(place,chat,seq)')
    db.execute('''CREATE TABLE IF NOT EXISTS history_term(
        origin INTEGER, word TEXT, seq INTEGER, PRIMARY KEY(origin,word,seq)) WITHOUT ROWID''')


def _words(text):
    return set(_WORD.findall(text.casefold()))


def _pack(words):
    # One SQLite call per document instead of a Python round trip per token.
    return json.dumps(list(words), ensure_ascii=False, separators=(',', ':'))


def _allowed(event, place):
    # These are all the original fields exposed by open_source. Neither
    # arbitrary metadata nor a guessed author from the line goes to a hit.
    fields = (place, event['id'], event['chat_id'], event['ts'], event['actor'],
              event['direction'], event['source'], event['source_id'] or '', event['text'])
    return (proof.telegram_revision_kind(event) != 'delete'
            and not any('\0' in field for field in fields) and not credential_floor(*fields))


def _retire(db, eid):
    # Only the displaced winner is tokenized again. No second copy of the
    # entire inverted index is needed to delete one message's postings.
    origin, body, seq = db.execute('''SELECT s.origin,e.body,h.seq FROM ev e
        CROSS JOIN history_stats s ON s.place=e.place AND s.chat=e.chat
        LEFT JOIN history_item h ON h.eid=e.id WHERE e.id=?''', (eid,)).fetchone()
    terms = set()
    if seq is not None:
        terms = _words(json.loads(body)['text'])
        db.executemany('DELETE FROM history_term WHERE origin=? AND word=? AND seq=?',
                       ((origin, word, seq) for word in terms))
        db.execute('DELETE FROM history_item WHERE seq=?', (seq,))
    db.execute('''UPDATE history_stats SET current=current-1,indexed=indexed-?,
                  searchable=searchable-? WHERE origin=?''', (seq is not None, bool(terms), origin))


def put(db, place, rec, lost):
    """After ev.put AND locator insertion, in the same import/append transaction."""
    if place is None or rec.get('kind') != 'conversation_message':
        return
    for eid in lost:
        _retire(db, eid)
    eid, chat = rec['id'], rec['chat_id']
    current, unprovable, version = db.execute('''SELECT current,unprovable,digest
        FROM ev CROSS JOIN locator USING(id) WHERE ev.id=?''', (eid,)).fetchone()
    allowed = bool(current and not unprovable and _allowed(rec, place))
    terms = _words(rec['text']) if allowed else set()
    origin, = db.execute('''INSERT INTO history_stats(place,chat,events,current,indexed,searchable)
        VALUES(?,?,1,?,?,?) ON CONFLICT(place,chat) DO UPDATE SET events=events+1,
        current=current+excluded.current,indexed=indexed+excluded.indexed,
        searchable=searchable+excluded.searchable RETURNING origin''',
        (place, chat, current, allowed, bool(terms))).fetchone()
    if allowed:
        seq = db.execute('''INSERT INTO history_item(eid,place,chat,version)
                            VALUES(?,?,?,?)''', (eid, place, chat, version)).lastrowid
        db.execute('INSERT INTO history_term SELECT ?,value,? FROM json_each(?)',
                   (origin, seq, _pack(terms)))


def verify(db):
    """Reopen only, after Store._scan compared ev and locator with every day.

    Check identities, not just counts. Keep one message and counters per
    original chat, not a Python copy of all words, bodies or event ids.
    """
    actual = {(p, c): (i, counts) for i, p, c, *counts in db.execute('SELECT * FROM history_stats')}
    expected = defaultdict(lambda: [0, 0, 0, 0])
    postings = 0
    rows = db.execute('''SELECT e.place,e.chat,e.current,e.unprovable,e.body,l.digest,
                         h.seq,h.place,h.chat,h.version FROM ev e
                         CROSS JOIN locator l ON l.id=e.id LEFT JOIN history_item h ON h.eid=e.id
                         WHERE e.place IS NOT NULL''')
    for place, chat, current, bad, body, digest, seq, p, c, version in rows:
        key = (place, chat)
        counts = expected[key]
        counts[0] += 1
        counts[1] += current
        event = json.loads(body) if current and not bad else None
        if not event or not _allowed(event, place):
            continue  # any extra item will fail the final cardinality check
        if seq is None or (p, c, version) != (place, chat, digest) or key not in actual:
            raise RuntimeError('restored history source mismatch')
        terms = _words(event['text'])
        counts[2] += 1
        counts[3] += bool(terms)
        origin = actual[key][0]
        found, = db.execute('''SELECT count(*) FROM json_each(?) t CROSS JOIN history_term h
            ON h.origin=? AND h.word=t.value AND h.seq=?''', (_pack(terms), origin, seq)).fetchone()
        if found != len(terms):
            raise RuntimeError('restored history posting missing')
        postings += len(terms)
    if (expected != {k: v[1] for k, v in actual.items()}
            or db.execute('SELECT count(*) FROM history_item').fetchone()[0] != sum(
                c[2] for c in expected.values())
            or db.execute('SELECT count(*) FROM history_term').fetchone()[0] != postings):
        raise RuntimeError('inconsistent restored history index')


@dataclass(frozen=True)
class View:
    chat: str
    place: str
    chats: tuple[str, ...]
    origins: tuple[int, ...]
    coverage: dict
    eligible: frozenset[str] | None = None


def view(store, chat, *, account=None, revisions=None):
    """Caller holds the Store/episode cut. No cross-place display-only grants."""
    import memory_life as life
    chat = str(chat)
    store.check(chat)
    place = store.resolve(chat)
    if credential_floor(place, chat):
        raise ValueError('invalid history scope')
    import forks_botapi
    if life._GROUP_KEY.fullmatch(chat):
        _, includes = life.group_compact_scope(chat, botapi_account=account)
    else:
        def includes(origin, mid):
            return origin == chat
    eligible = None
    if account:
        eligible = forks_botapi.history_ids(store, chat, account, revisions)
    elif forks_botapi.present(store.db, place):
        # A bare Telegram key cannot authorize a mutable Desk mirror.
        eligible = frozenset()
    rows = [tuple(r) for r in store.db.execute('''SELECT origin,chat,events,current,indexed,searchable
        FROM history_stats WHERE place=? ORDER BY chat''', (place,)) if includes(r[1], None)
        and (not account or r[1] not in revisions['blocked'])]
    counts = {key: sum(r[i] for r in rows) for i, key in enumerate(_COUNTS, 2)}
    if eligible is not None:
        # Do not advertise another account's counts or search terms.
        counts = dict.fromkeys(_COUNTS, len(eligible))
        counts['searchable'] = sum(bool(_words(json.loads(r[0])['text'])) for r in store.db.execute(
            'SELECT body FROM ev WHERE id IN (SELECT value FROM json_each(?))', (_pack(eligible),)))
        counts['scope_filter'] = 'verified_botapi_mirror_only'
    counts.update(excluded=counts['current'] - counts['indexed'], scope='room:' + place,
                  partial=True, conversation=chat, includes=frame_language.text('life.history_scope'),
                  origins=len(rows), match='literal_word_or', order='newest_indexed_first')
    return View(chat, place, tuple(r[1] for r in rows), tuple(r[0] for r in rows), counts, eligible)


@contextmanager
def scope(store, chat, *, replay=True):
    """Keep Store and route stable through proof. Only selection readers that
    reject packets with pending edits may skip replay (also outside activate).
    """
    import memory_life as life
    import forks_botapi
    chat = str(chat)
    if account := forks_botapi.requested(chat):
        with life._group_archive(chat, account) as revisions:
            if revisions is None:
                raise ValueError('Bot API archive guard unavailable')
            with store.lock:
                yield view(store, chat, account=account, revisions=revisions)
    elif life._GROUP_KEY.fullmatch(chat):
        import forks_archive
        import telegram_routes as routes
        guard = forks_archive.cut_guard(store, routes.room_of(chat)) if replay else store.lock
        with guard, routes.locked_read_scope(chat):
            yield view(store, chat)
    else:
        with store.lock:
            yield view(store, chat)


def open_source(store, view, address, version):
    """Read one exact original under scope(), independent of posting/vector hits."""
    from forks_selection import _original
    if not address.startswith('life:') or not version:
        return None
    eid = address[5:]
    if view.eligible is not None and eid not in view.eligible:
        return None
    row = store.db.execute('''SELECT chat,covered FROM ev WHERE id=? AND place=? AND current=1''',
                           (eid, view.place)).fetchone()
    if not row or row[0] not in view.chats:
        return None
    source = _original(store, view.place, eid, version)
    if not source:
        return None
    event, digest = source
    if event['source'] == 'botapi' and view.eligible is None:
        return None
    if event['chat_id'] != row[0] or store.resolve(row[0]) != view.place:
        return None
    import forks_archive
    key = proof.telegram_message_key(event)
    caution = {'caution': frame_language.text('life.caution')} if (
        key and forks_archive.disputed(store.db, *key)) else {}
    return dict(address=address, version=digest, text=event['text'], chat=event['chat_id'], **caution,
                actor=event['actor'], ts=event['ts'], source=event['source'],
                source_id=event['source_id'], message_direction=event['direction'],
                visibility='room:' + view.place, covered=bool(row[1]))


def _stamp(store, view, words, eid, offset):
    # Never expose the global admission sequence or another room's volume.
    key = None if words is None else sorted(words)
    data = [store.incarnation, view.chat, view.chats, [view.coverage[k] for k in _COUNTS], key, eid, offset]
    if view.eligible is not None:
        data.append(sorted(view.eligible))
    return eid + ':' + sha256(json.dumps(data, separators=(',', ':')).encode()).hexdigest()


def _seek(db, origins, words, before, take):
    # Merge OR branches by row id; bound both memory and each posting probe
    # even after ANALYZE. Duplicated hits count only once, also across pages.
    best = set()
    for origin in origins:
        for word in words:
            best.update(r[0] for r in db.execute('''SELECT seq FROM history_term
                WHERE origin=? AND word=? AND seq<? ORDER BY seq DESC LIMIT ?''',
                (origin, word, before, take)))
            if len(best) > take:
                best = set(heapq.nlargest(take, best))
    return sorted(best, reverse=True)


def _browse(db, cut, before, take):
    # Limit each origin independently. Scanning backwards on the global seq
    # would walk arbitrarily much inaccessible history for a quiet topic.
    return heapq.nlargest(take, (row[0] for chat in cut.chats for row in db.execute('''
        SELECT seq FROM history_item INDEXED BY history_browse
        WHERE place=? AND chat=? AND seq<? ORDER BY seq DESC LIMIT ?''',
        (cut.place, chat, before, take))))


def _eligible_seek(db, eligible, words, before, take):
    # The mutable archive can withdraw an otherwise indexed item. Apply
    # its proof before the page limit, never after ranking another bot.
    condition = '' if words is None else '''AND EXISTS (
        SELECT 1 FROM json_each(?) w CROSS JOIN history_term t
        ON t.word=w.value AND t.origin=s.origin AND t.seq=h.seq)'''
    args = [_pack(eligible), before]
    if words is not None:
        args.append(_pack(words))
    return [r[0] for r in db.execute(f'''SELECT h.seq FROM json_each(?) a
        CROSS JOIN history_item h ON h.eid=a.value
        CROSS JOIN history_stats s ON s.place=h.place AND s.chat=h.chat
        WHERE h.seq<? {condition} ORDER BY h.seq DESC LIMIT ?''', (*args, take))]


def page(store, cut, *, words, limit, offset=0, link_version=''):
    """Under scope(): bind the keyset to the election, query (None = browse) and ordinal."""
    if words is not None and not words:
        raise ValueError('history search needs a word')
    db = store.db
    before = 2**63 - 1
    if offset:
        anchor = link_version.rpartition(':')[0]
        if link_version != _stamp(store, cut, words, anchor, offset):
            raise ValueError('history changed; restart search')
        row = db.execute('SELECT seq,chat FROM history_item WHERE eid=? AND place=?',
                         (anchor, cut.place)).fetchone()
        if not row or row[1] not in cut.chats:
            raise ValueError('history cursor no longer visible')
        before = row[0]
    coverage = dict(cut.coverage)
    if words is None:
        coverage['match'] = 'all_indexed'
    if cut.eligible is not None:
        keys = _eligible_seek(db, cut.eligible, words, before, limit+1)
    elif words is None:
        keys = _browse(db, cut, before, limit + 1)
    else:
        keys = _seek(db, cut.origins, words, before, limit + 1)
    results = []
    for seq in keys[:limit]:
        row = db.execute('SELECT eid,version FROM history_item WHERE seq=?', (seq,)).fetchone()
        hit = open_source(store, cut, 'life:' + row[0], row[1]) if row else None
        if not hit or (words is not None and not words.intersection(_words(hit['text']))):
            raise RuntimeError('history index does not match original')
        results.append(hit)
    more = len(keys) > limit
    return dict(results=results, coverage=coverage, next_offset=offset + limit if more else None,
                link_version=_stamp(store, cut, words, row[0], offset + limit) if more else '')


def navigate(store, chat, *, action, query='', address='', version='', mode='fts', limit=5,
             offset=0, link_version=''):
    """Search and browse use keysets, not SQL OFFSET.

    Open returns the entire original; the tool pages its text in characters.
    """
    if (action not in ('search', 'open', 'browse') or mode not in ('fts', 'hybrid')
            or (action == 'browse' and query)
            or type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0):
        raise ValueError('invalid history navigation')
    with scope(store, chat) as cut:
        if action == 'open':
            hit = open_source(store, cut, address, version)
            return dict(results=[hit] if hit else [], coverage=cut.coverage,
                        next_offset=None, link_version='')
        return page(store, cut, words=None if action == 'browse' else _words(query),
                    limit=limit, offset=offset, link_version=link_version)
