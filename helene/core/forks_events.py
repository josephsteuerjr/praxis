"""Disposable Life projection; no route, append or transaction ownership here.

The importer feeds validated day records in journal order, then the sole append
path feeds durable deltas. Callers pass the *resolved* Life place, from the same
cut of bindings and routes throughout a transaction. Original chat keys are
preserved. A place governs display and dedupe, NOT Telegram revision identity:
all topics of one Telegram peer share a message namespace. A revision can
therefore displace a folded source even outside its own display place.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict

import memory_provenance as provenance


def init(db: sqlite3.Connection) -> None:
    # executescript would implicitly commit a caller's pending transaction.
    db.execute("""CREATE TABLE IF NOT EXISTS ev(
        id TEXT NOT NULL PRIMARY KEY, place TEXT, chat TEXT, mid INTEGER,
        ts REAL, body TEXT NOT NULL, current INTEGER NOT NULL,
        covered INTEGER NOT NULL DEFAULT 0, dedupe TEXT,
        unprovable INTEGER NOT NULL DEFAULT 0,
        peer TEXT)""")
    db.execute('CREATE INDEX IF NOT EXISTS ev_conversation ON ev(place,ts,id)')
    db.execute("CREATE INDEX IF NOT EXISTS ev_botapi ON ev(place,peer) WHERE peer GLOB 'botapi:*'")
    db.execute("CREATE INDEX IF NOT EXISTS ev_native ON ev(peer,place) WHERE mid IS NOT NULL")
    db.execute("""CREATE INDEX IF NOT EXISTS ev_hot ON ev(place,ts,id)
                  WHERE current=1 AND covered=0""")
    db.execute("""CREATE INDEX IF NOT EXISTS ev_mid ON ev(place,mid,current)
                  WHERE mid IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS ev_winner ON ev(peer,mid)
                  WHERE mid IS NOT NULL AND current=1""")
    db.execute("""CREATE INDEX IF NOT EXISTS ev_dedupe ON ev(place,dedupe,ts,id)
                  WHERE dedupe IS NOT NULL""")


def _key(value) -> str:
    if type(value) not in (str, int):
        raise ValueError('forks: missing Life place')
    key = str(value)
    if not key or key.strip() != key or '\0' in key:
        raise ValueError('forks: malformed Life place')
    if '__topic__' in key and not re.fullmatch(r'-[1-9][0-9]*__topic__[1-9][0-9]{0,18}', key):
        raise ValueError('forks: malformed Telegram topic')
    return key


def check_route(chat, place) -> str:
    """Check a resolved pair, not a substitute for looking up the binding.

    A branch may be itself, an alias of General, or an artifact of a real
    topic. Neither a root nor a DM may be silently mapped to another room.
    """
    chat, place = _key(chat), _key(place)
    if chat != place and ('__topic__' not in chat or
                          chat.partition('__topic__')[0] != place.partition('__topic__')[0]):
        raise ValueError('forks: foreign Life place')
    return place


def validate_bindings(mapping: dict) -> None:
    """Validate a decoded, duplicate-key-checked places.json before use."""
    if not isinstance(mapping, dict):
        raise ValueError('forks: malformed Life bindings')
    for chat, place in mapping.items():
        if not isinstance(chat, str) or not isinstance(place, str) or place in mapping:
            # Life's immutable same_conversation is one hop, not transitive.
            raise ValueError('forks: ambiguous Life bindings')
        check_route(chat, place)


def _places(place, shared_room):
    place = _key(place)
    if shared_room is None:
        return (place,)
    # Caller additionally proves whole-room reading via Life._shared_epoch_root.
    if '__topic__' not in place or _key(shared_room) != place.partition('__topic__')[0]:
        raise ValueError('forks: foreign shared room')
    return place, str(shared_room)


def _mid(value) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError('forks: unsupported Telegram message id')
    return value


def _unprovable(rec):
    if provenance.event_row_indexable(rec):
        return False
    import memory_life as life
    if life._empty_window_delivery(rec) and provenance.event_row_indexable(dict(rec, text='x')):
        # Keep the immutable delivery receipt and its dedupe key, not a
        # fictitious blank turn, selectable evidence or fold pressure.
        return 2
    # Oversized messages still belong in the tape. Never shorten their bytes
    # or turn them into foldable evidence. Reject other malformed envelopes.
    text = rec.get('text')
    if (isinstance(text, str) and len(text) > 20_000 and bool(text.strip())
            and provenance.event_row_indexable(dict(rec, text='x'))):
        return True
    raise ValueError('forks: malformed Life event')


def encode(rec):
    return json.dumps(rec, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def put(db: sqlite3.Connection, place, rec: dict, *, journal_order=False) -> set[str]:
    """Return displaced winners, including covered ones, for fold invalidation.

    Non-conversation events and rows outside the projection (place=None) only
    reserve IDs. A caller projecting continuity must include the entire peer.
    """
    eid = rec.get('id')
    if not isinstance(eid, str) or not eid:
        raise ValueError('forks: missing Life event id')
    displaced = set()
    chat = rec.get('chat_id')
    # One election domain per actual transport and account, not per filename.
    # A Telegram MTProto message and a Bot API mirror can even share a number.
    peer = str(chat).partition('__topic__')[0] if chat is not None else None
    resolved = mid = ts = key = None
    current = unprovable = False
    if place is not None and rec.get('kind') == 'conversation_message':
        resolved = check_route(chat, place)
        unprovable = _unprovable(rec)
        ts = provenance._event_epoch(rec['ts'])
        key = rec.get('dedupe_key')
        current = True
        if (str(rec['source']).casefold() == 'botapi' or
                rec['source'] == 'window' and str(chat).isdecimal() and rec['meta'].get('telegram_account')):
            peer = f"botapi:{rec['meta'].get('telegram_account') or 'legacy'}:{peer}"
        revision = provenance._revision_rank(rec)
        if revision is not None:
            (peer, native), rank = revision
            mid = _mid(native)
            if not all(math.isfinite(x) for x in rank if isinstance(x, float)):
                raise ValueError('forks: non-finite Life revision rank')
            previous = db.execute(
                'SELECT body FROM ev INDEXED BY ev_winner WHERE peer=? AND mid=? AND current=1',
                (peer, mid)).fetchone()
            if previous is not None:
                old = json.loads(previous[0])
                _, old_rank = provenance._revision_rank(old)
                # The canonical proof orders equal ranks by file/line. Only
                # callers with that ordering may decide a conflicting tie.
                if rank == old_rank and eid < old['id'] and not journal_order:
                    raise ValueError('forks: conflicting Life and proof revision order')
                current = rank >= old_rank
                if current:
                    displaced.add(old['id'])
    body = encode(rec)
    try:
        db.execute('''INSERT INTO ev(id,place,chat,mid,ts,body,current,covered,dedupe,unprovable,peer)
                      VALUES(?,?,?,?,?,?,?,0,?,?,?)''',
                   (eid, resolved, chat, mid, ts, body, current, key, unprovable, peer))
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
            raise
        raise ValueError('forks: duplicate Life event id') from exc
    for old_id in displaced:
        db.execute('UPDATE ev SET current=0 WHERE id=?', (old_id,))
    return displaced


def dedupe(db: sqlite3.Connection, chat, key) -> dict | None:
    """Like _recent_duplicate across aliases of the supplied resolved place."""
    if not key:
        return None
    row = db.execute('''SELECT body FROM ev INDEXED BY ev_dedupe WHERE place=? AND dedupe=?
                        ORDER BY ts DESC,id DESC LIMIT 1''', (_key(chat), str(key))).fetchone()
    return json.loads(row[0]) if row is not None else None


def hot_row(row, unprovable):
    """One detached current Life record in the epoch reader's display shape."""
    direction = row['direction']
    if direction not in ('in', 'out'):
        direction = 'out' if row['actor'].casefold() == 'praxis' else 'in'
    return dict(id=row['id'], source_id=row['source_id'], source=row['source'],
                chat=row['chat_id'], line=row['text'], actor=row['actor'],
                direction=direction, ts=row['ts'], meta=row['meta'],
                unprovable=bool(unprovable), state_residual=False)


def hot(db: sqlite3.Connection, place, *, shared_room=None, limit=None) -> list[dict]:
    """Detached, chronological uncovered winners, preserving the original chat."""
    places = _places(place, shared_room)
    marks = ','.join('?' for _ in places)
    if limit and limit > 0 and len(places) == 1:
        rows = db.execute('''SELECT body,unprovable FROM ev INDEXED BY ev_hot
            WHERE place=? AND current=1 AND covered=0 AND unprovable<>2 ORDER BY ts DESC,id DESC LIMIT ?''',
                          (place, limit)).fetchall()
        return [hot_row(json.loads(body), flag) for body, flag in reversed(rows)]
    result = []
    for body, unprovable in db.execute(f'''
        SELECT body,unprovable FROM ev INDEXED BY ev_hot
        WHERE place IN ({marks}) AND current=1 AND covered=0 AND unprovable<>2 ORDER BY ts,id''', places):
        result.append(hot_row(json.loads(body), unprovable))
    return result


def _requested_mids(peer, hot, occurrences):
    mids = set()
    for row in hot:
        if str(row.get('source') or '').casefold() != 'telegram':
            continue
        if _key(row['chat']).partition('__topic__')[0] != peer:
            raise ValueError('forks: foreign hot row')
        head = str(row.get('source_id') or '').partition(':')[0]
        if head.isdecimal() and 0 < int(head) < 2**63:
            mids.add(int(head))
    for occurrence in occurrences:
        if 'gap' in occurrence:
            continue
        row = occurrence['row']
        if str(row.get('peer_id', peer)) != peer:
            raise ValueError('forks: foreign archive occurrence')
        if row.get('message_id') is None:
            continue  # topic metadata, not a message
        mid = _mid(row['message_id'])
        mids.add(mid)
        source = row.get('life_source')
        if isinstance(source, dict) and 'source_id' in source:
            head = str(source['source_id']).partition(':')[0]
            if head.isdecimal() and int(head) != mid:
                raise ValueError('forks: conflicting archive and Life identities')
    return sorted(mids)


def joins(db: sqlite3.Connection, place, peer_id, hot, occurrences, *, shared_room=None):
    """Return only the IDs and Room.joins buckets the tape can consult.

    Fetch losing revisions too, including covered ones. Signatures consult only
    selected places, never another peer or an unselected topic. A peer-wide
    winner in another place displaces the old event without lending its words
    or granting coverage to the old place. Bucket order is (ts,id).
    """
    import memory_life as life

    places = _places(place, shared_room)
    peer = places[0].partition('__topic__')[0]
    if str(peer_id) != peer:
        raise ValueError('forks: foreign tape peer')
    mids = _requested_mids(peer, hot, occurrences)
    current = {row['id'] for row in hot if not row.get('state_residual')}
    covered, deleted = set(), set()
    exact, revisions, lineage = defaultdict(list), defaultdict(list), {}
    # Stay under 999 parameters even with two places (two binds per probe).
    batch = 480 // len(places)
    for start in range(0, len(mids), batch):
        probes = [(key, mid) for mid in mids[start:start + batch] for key in places]
        values = ','.join('(?,?)' for _ in probes)
        # Anchor every point lookup even after ANALYZE. Two IN lists can
        # degenerate into a scan of one large place for a handful of IDs.
        rows = db.execute(f'''WITH wanted(p,m) AS (VALUES {values})
            SELECT e.body,e.current,e.covered FROM wanted w CROSS JOIN ev e INDEXED BY ev_mid
            WHERE e.place=w.p AND e.mid=w.m AND e.mid IS NOT NULL ORDER BY e.mid,e.ts,e.id''',
                          tuple(v for probe in probes for v in probe))
        records = []
        for body, winner, folded in rows:
            event = json.loads(body)
            records.append(event)
            if winner:
                current.add(event['id'])
            if folded:
                covered.add(event['id'])
        for mid, eid, signature, tombstone in life.epoch_telegram_rows(records, peer):
            exact[signature].append(eid)
            if ':edit:' in signature[0] or signature[0].endswith(':delete'):
                revisions[signature[:2]].append(eid)
            if eid in current:
                lineage[mid] = (eid,)
                if tombstone:
                    deleted.add(mid)
    buckets = ({k: tuple(v) for k, v in exact.items()},
               {k: tuple(v) for k, v in revisions.items()}, lineage, deleted)
    return sorted(covered), sorted(current), buckets
