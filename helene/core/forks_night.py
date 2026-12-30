"""Night readers for the admitted Life cut. No cursor files or day scans.

A daily freshness census intentionally visits every place, but only its latest
hot timestamp. The audit is different: a bounded window across *all* rooms.
Keep the last eight ids per original compact directory, as the file reader did,
so even a room with a million new folds cannot fill all forty slots or make
the query enumerate its entire history.
"""
from __future__ import annotations

import json

from core.secrets import credential_floor


class PendingRevision(RuntimeError):
    """Archive has advanced ahead of Life for this peer only."""


def init(db):
    db.execute('CREATE INDEX IF NOT EXISTS night_recent ON ev(ts,id) WHERE current=1')
    db.execute('CREATE INDEX IF NOT EXISTS night_place ON ev(place,ts,id) WHERE current=1')
    db.execute('''CREATE TABLE IF NOT EXISTS fold_night(
        chat TEXT, id TEXT, created TEXT, PRIMARY KEY(chat,id)) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS night_window ON fold_night(created,id)')
    # Import need not be in time order. An in-place rewrite does not change
    # the canonical creation date. Currentness is checked at read time.
    db.execute('''CREATE TRIGGER IF NOT EXISTS night_append AFTER INSERT ON fold_body
        BEGIN
          INSERT INTO fold_night VALUES(json_extract(new.meta,'$.chat_id'),new.id,
                                        json_extract(new.meta,'$.created_at'));
          DELETE FROM fold_night WHERE chat=json_extract(new.meta,'$.chat_id')
            AND id < (SELECT id FROM fold_night WHERE chat=json_extract(new.meta,'$.chat_id')
                      ORDER BY id DESC LIMIT 1 OFFSET 7);
        END''')


def check_peer(store, peer):
    """Caller holds Store.lock. Never certify pre-edit text while Life lags."""
    import forks_archive
    peer = str(peer)
    if not peer.startswith('-') or not peer[1:].isdecimal():
        return
    forks_archive.check(store, peer)
    if store.db.execute('''SELECT 1 FROM archive_receipt INDEXED BY archive_replay
                           WHERE peer=? AND pending=1 AND revision=1 LIMIT 1''', (peer,)).fetchone():
        raise PendingRevision('pending archive revision; retry after Life reconciliation')


def places(store):
    with store.lock:
        store.check()
        return [row[0] for row in store.db.execute(
            'SELECT DISTINCT place FROM route INDEXED BY route_place ORDER BY place')]


def last_activity(store, place):
    with store.lock:
        store.check(place)
        check_peer(store, str(place).partition('__topic__')[0])
        row = store.db.execute('''SELECT ts FROM ev INDEXED BY ev_hot
            WHERE place=? AND current=1 AND covered=0 ORDER BY ts DESC,id DESC LIMIT 1''',
                               (store.resolve(place),)).fetchone()
        return row[0] if row else None


def room_feeds(store, done):
    """One profile per Telegram peer. Keep the newest topic's scoped reader."""
    import memory_life as life
    feeds = {}
    for place in places(store):
        if not life._GROUP_KEY.fullmatch(place):
            continue  # DMs and local keys have no Telegram room profile.
        peer = place.partition('__topic__')[0]
        if f'room:{peer}' in done or (peer in feeds and feeds[peer] is None):
            continue
        try:
            ts = last_activity(store, place)
        except PendingRevision:
            feeds[peer] = None
            continue
        if ts is not None and (peer not in feeds or ts > feeds[peer][0]):
            feeds[peer] = (ts, place)
    return feeds


def recent_compacts(store, since_ts, limit):
    import memory_life as life
    with store.lock:
        store.check()
        rows = store.db.execute('''SELECT n.created,b.meta FROM fold_night n INDEXED BY night_window
            CROSS JOIN fold_body b ON b.id=n.id WHERE n.created>=?
            ORDER BY n.created DESC,n.id DESC LIMIT ?''', (life._utc_iso(since_ts), limit))
        return [json.loads(meta) for created, meta in rows if life._epoch(created) >= since_ts]


def _audit_row(store, meta, *, read_body):
    """Caller holds the gate. Headers/edges are immutable; recaps and visibility aren't."""
    chat = meta['chat_id']
    store.check(chat)
    import forks_botapi
    if forks_botapi.present(store.db, store.resolve(chat)):
        return None  # The night reader has no live account/archive guard.
    check_peer(store, chat.partition('__topic__')[0])
    return store.db.execute('''SELECT b.digest, CASE WHEN ? THEN b.recap END
        FROM fold f JOIN fold_body b ON b.id=f.id
        WHERE f.id=? AND f.place=? AND f.presentable=1''',
                            (read_body, meta['id'], store.resolve(chat))).fetchone()


def audit_inputs(store, meta, done):
    """Recheck each candidate, including changes while the last auditor ran."""
    with store.lock:
        row = _audit_row(store, meta, read_body=True)
        if not row or (meta['id'], row[0]) in done or credential_floor(row[1]):
            return None
        events = {}
        for eid in meta['source_event_ids'][:120]:
            body, = store.db.execute('SELECT body FROM ev WHERE id=? AND current=1', (eid,)).fetchone()
            events[eid] = json.loads(body)
        return events, row[1][:8000], row[0]


def audit_current(store, meta, version):
    """Check the full recap and all dependencies under the verdict append gate."""
    try:
        row = _audit_row(store, meta, read_body=False)
    except PendingRevision:
        return False
    return row is not None and row[0] == version


def recent(store, limit, place=None):
    """Current conversation messages, including covered ones, in time order."""
    with store.lock:
        store.check(place)
        if place is None:
            rows = store.db.execute('''SELECT body FROM ev INDEXED BY night_recent
                WHERE current=1 ORDER BY ts DESC,id DESC LIMIT ?''', (limit,))
        else:
            rows = store.db.execute('''SELECT body FROM ev INDEXED BY night_place
                WHERE place=? AND current=1 ORDER BY ts DESC,id DESC LIMIT ?''',
                                    (store.resolve(place), limit))
        # Apply eligibility *after* LIMIT: no walking an unbounded tail of
        # excluded messages to fill six slots. Deletion tombstones are not text.
        out = []
        for body, in rows:
            row = json.loads(body)
            if row['source'] == 'botapi':
                continue  # Manual history rechecks the mutable mirror under its own guard.
            if store.db.execute('SELECT 1 FROM history_item WHERE eid=?', (row['id'],)).fetchone():
                out.append(row)
        if place is not None and str(place).startswith('-'):
            import memory_life as life
            import memory_provenance as proof
            _, includes = life.group_compact_scope(str(place))
            # A historical union does not grant a newly split topic access
            # to the old neighbour's lines. Never scan backwards to fill gaps.
            out = [row for row in out if includes(row['chat_id'],
                   (proof.telegram_message_key(row) or (None, None))[1])]
        for peer in {row['chat_id'].partition('__topic__')[0] for row in out}:
            check_peer(store, peer)
        return out[::-1]


def dossier(store, slug):
    """Read the canonical bytes once, not the potentially lagging Markdown index."""
    import forks_legacy
    import people
    with store.lock:
        store.check()
        if (not slug or '/' in slug or slug.startswith('room:')
                or people.PEOPLE_DIR.resolve() != store.root / 'people'):
            raise RuntimeError('night verification dossier outside active Store')
        doc = forks_legacy._read(store, f'memory/people/{slug}.md')
        if doc is None:
            raise RuntimeError('night verification dossier changed or unavailable')
        return doc


def validate(store, sources, profiles, dossiers):
    """The voice may answer after an edit. Check only the cited input rows."""
    import memory_life as life
    import forks_documents
    with store.lock:
        store.check()
        for profile in profiles:
            forks_documents.require_version(store.root, profile.peer, profile.version)
        for slug, version in dossiers:
            if dossier(store, slug)[0] != version:
                raise RuntimeError('night verification dossier changed')
        peers = set()
        scopes = {}
        for eid, place in sources:
            row = store.db.execute('SELECT peer,chat,mid FROM ev WHERE id=? AND current=1',
                                   (eid,)).fetchone()
            if not row:
                raise RuntimeError('night verification source superseded')
            if place and place.startswith('-'):
                if place not in scopes:
                    store.check(place)
                    scopes[place] = life.group_compact_scope(place)[1]
                if not scopes[place](row[1], row[2]):
                    raise RuntimeError('night verification source left room scope')
            peers.add(row[0])
        for peer in peers:
            check_peer(store, peer)
