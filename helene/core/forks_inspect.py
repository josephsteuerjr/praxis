"""Life inspection against the active cut. No cursor repairs on a read.

A panel needs counters, not message bodies. The compact catalogue includes
history, not just the displayed frontier. Exact refresh inspection is separate:
walk stale components, their replacement candidates and applicable receipts only.
"""
from __future__ import annotations

import contextlib
import hashlib
import heapq
import itertools
import json

import forks_archive as archive
import memory_life as life
import memory_provenance as proof
import telegram_routes as routes


def _catalogue_row(raw, recap):
    return json.dumps(life._compact_row(json.loads(raw), recap=recap), ensure_ascii=False)


def init(db):
    db.create_function('life_tokens', 1, life.estimate_tokens, deterministic=True)
    db.create_function('life_catalogue', 2, _catalogue_row, deterministic=True)
    for statement in (
        '''CREATE TABLE IF NOT EXISTS fold_metrics(
           place TEXT PRIMARY KEY, hot INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
           covered INTEGER DEFAULT 0, shown INTEGER DEFAULT 0, bootstrap INTEGER DEFAULT 0) WITHOUT ROWID''',
        'CREATE TABLE IF NOT EXISTS fold_totals(id INTEGER PRIMARY KEY,events INTEGER,episodes INTEGER,legacy INTEGER)',
        'INSERT OR IGNORE INTO fold_totals VALUES(1,0,0,0)',
        '''CREATE TRIGGER IF NOT EXISTS life_new AFTER INSERT ON ev BEGIN
             UPDATE fold_totals SET events=events+1 WHERE id=1;
             INSERT INTO fold_metrics(place,hot,tokens)
             SELECT new.place,new.current AND new.unprovable<>2,
                    CASE WHEN new.current AND new.unprovable<>2 THEN life_tokens(json_extract(new.body,'$.text')) ELSE 0 END
             WHERE new.place IS NOT NULL ON CONFLICT(place) DO UPDATE SET
             hot=hot+excluded.hot,tokens=tokens+excluded.tokens;
           END''',
        # Current and uncovered can each only retire, never be reinstated.
        '''CREATE TRIGGER IF NOT EXISTS life_cold AFTER UPDATE OF current,covered ON ev
           WHEN old.current=1 AND old.covered=0 AND old.unprovable<>2 AND (new.current=0 OR new.covered=1) BEGIN
             UPDATE fold_metrics SET hot=hot-1,tokens=tokens-life_tokens(json_extract(old.body,'$.text'))
             WHERE place=old.place;
           END''',
        '''CREATE TRIGGER IF NOT EXISTS life_fold AFTER INSERT ON fold BEGIN
             INSERT INTO fold_metrics(place,covered,shown) VALUES(new.place,1,new.presentable)
             ON CONFLICT(place) DO UPDATE SET covered=covered+1,shown=shown+new.presentable;
           END''',
        '''CREATE TRIGGER IF NOT EXISTS life_retire AFTER UPDATE OF presentable ON fold BEGIN
             UPDATE fold_metrics SET shown=shown+new.presentable-old.presentable WHERE place=new.place;
           END''',
        '''CREATE INDEX IF NOT EXISTS life_receipt ON ev(chat,json_extract(body,'$.source_id'))
           WHERE json_extract(body,'$.kind')='memory_compact_refresh' ''',
        '''CREATE TABLE IF NOT EXISTS fold_refresh(
           place TEXT, id TEXT, PRIMARY KEY(place,id)) WITHOUT ROWID''',
        '''CREATE TRIGGER IF NOT EXISTS life_refresh AFTER UPDATE OF presentable ON fold
           WHEN old.presentable=1 AND new.presentable=0 BEGIN
             INSERT INTO fold_refresh VALUES(new.place,new.id);
           END''',
        '''CREATE INDEX IF NOT EXISTS life_tier ON fold(place,tier,first_epoch,id)
           WHERE presentable=1 AND shown_parents=0''',
        '''CREATE TABLE IF NOT EXISTS fold_listing(id TEXT PRIMARY KEY,place TEXT,scope TEXT,
           tier INTEGER,first_ts TEXT,last_ts TEXT,record TEXT) WITHOUT ROWID''',
        '''CREATE TRIGGER IF NOT EXISTS life_list_add AFTER INSERT ON fold_origin BEGIN
             INSERT INTO fold_listing SELECT new.id,new.place,new.scope,new.tier,json_extract(meta,'$.first_ts'),
             json_extract(meta,'$.last_ts'),life_catalogue(meta,recap) FROM fold_body WHERE id=new.id;
           END''',
        '''CREATE TRIGGER IF NOT EXISTS life_list_old AFTER INSERT ON fold_legacy BEGIN
             INSERT INTO fold_listing VALUES(new.id,new.place,json_array(json_extract(new.meta,'$.chat_id')),
             json_extract(new.meta,'$.tier'),json_extract(new.meta,'$.first_ts'),json_extract(new.meta,'$.last_ts'),
             life_catalogue(new.meta,new.recap));
             UPDATE fold_totals SET legacy=legacy+1 WHERE id=1;
             INSERT OR IGNORE INTO fold_metrics(place) VALUES(new.place);
           END''',
        '''CREATE TRIGGER IF NOT EXISTS life_list_edit AFTER UPDATE OF recap ON fold_body BEGIN
             UPDATE fold_listing SET record=life_catalogue(new.meta,new.recap) WHERE id=new.id;
           END''',
    ):
        db.execute(statement)
    for name, keys in (('global',''), ('local','place,'), ('scope','place,scope,')):
        for by_tier in ('', 'tier,'):
            for order in ('first_ts', 'last_ts'):
                index = _index(name, bool(by_tier), order)
                db.execute(f'CREATE INDEX IF NOT EXISTS {index} ON fold_listing({keys}{by_tier}{order},id)')


def _index(name, tier, order):
    return f'list_{name}_{int(tier)}_{order}'


def startup(store):
    with store.transaction():
        store.check()
        db = store.db
        db.execute("UPDATE control SET status='loading'")
        events, legacy = db.execute('SELECT events,legacy FROM fold_totals WHERE id=1').fetchone()
        covered = db.execute('SELECT coalesce(sum(covered),0) FROM fold_metrics').fetchone()[0]
        for table, expected in [('ev',events), ('fold',covered), ('fold_legacy',legacy),
                                ('fold_listing',covered+legacy)]:
            if db.execute('SELECT count(*) FROM '+table).fetchone()[0] != expected:
                raise RuntimeError('incomplete Life catalogue: offline import required')
        # A cold import sees receipts before their compacts. Reconstruct work
        # once per affected place, never once per node of a rolling history.
        db.execute('DELETE FROM fold_refresh')
        db.execute('''INSERT INTO fold_refresh SELECT place,id FROM fold INDEXED BY stale_by_place
                      WHERE presentable=0''')
        for place, in db.execute('''SELECT DISTINCT chat FROM ev INDEXED BY life_receipt
                WHERE json_extract(body,'$.kind')='memory_compact_refresh' '''):
            if has_debt(db,place):
                _settle(store,place)
        db.execute('UPDATE fold_totals SET episodes=? WHERE id=1',
                   (sum(1 for _ in life.EPISODES_DIR.glob('*/*.md')),))
        db.execute('UPDATE fold_metrics SET bootstrap=0 WHERE bootstrap<>0')
        for path in life.STATE_DIR.glob('*.json'):
            if life.is_state_file(path):
                state = json.loads(path.read_bytes())
                place = store.resolve(state['chat_id'])
                if place == state['chat_id']:
                    db.execute('''INSERT INTO fold_metrics(place,bootstrap) VALUES(?,?)
                                  ON CONFLICT(place) DO UPDATE SET bootstrap=excluded.bootstrap''',
                               (place, bool(state.get('bootstrap_v1'))))
        store._ready()


def episode(store, path, text):
    # Episode files are secondary evidence, not inputs to the graph. A crash
    # after the file write is reconciled on the next admission.
    with store.transaction():
        store.check()
        store.db.execute("UPDATE control SET status='loading'")
        with path.open('x', encoding='utf-8') as target:
            target.write(text)
        store.db.execute('UPDATE fold_totals SET episodes=episodes+1 WHERE id=1')
        store._ready()


def _metrics(db, place):
    return db.execute('SELECT hot,tokens,covered,shown,bootstrap FROM fold_metrics WHERE place=?',
                      (place,)).fetchone() or (0, 0, 0, 0, 0)


def stream(db, place):
    hot, tokens, _, _, bootstrap = _metrics(db, place)
    tiers = {str(k): n for k, n in db.execute('SELECT tier,n FROM pressure WHERE place=? AND n>0', (place,))}
    return dict(chat_id=place, hot=hot, hot_tokens=tokens, frontier=sum(tiers.values()),
                tiers=tiers, bootstrap=bool(bootstrap))


def status(store):
    with store.lock:
        store.check()
        db = store.db
        events, episodes, legacy = db.execute('SELECT events,episodes,legacy FROM fold_totals WHERE id=1').fetchone()
        streams = [stream(db, place) for place, in db.execute('SELECT place FROM fold_metrics ORDER BY place')]
        compacts = db.execute('SELECT coalesce(sum(covered),0) FROM fold_metrics').fetchone()[0]
        out = dict(events=events, episodes=episodes, streams=streams, compacts=compacts+legacy,
                   hot_lo=life.HOT_LO, hot_hi=life.HOT_HI, token_cap=life.HOT_TOKEN_CAP)
        # Global telemetry describes admitted Life, not a fresh Telegram cut.
        # Never write unrelated rooms for the panel. Scoped reads replay first.
        pending = [p for p, in db.execute('''SELECT DISTINCT peer FROM archive_receipt
                   INDEXED BY archive_replay WHERE pending=1 AND revision=1''')]
        if pending:
            out['pending_revision_peers'] = pending
        return out


@contextlib.contextmanager
def cut(store, chat):
    wake = str(chat)
    guard = (archive.cut_guard(store, routes.room_of(wake))
             if life._GROUP_KEY.fullmatch(wake) else store.lock)
    with guard:
        store.check()
        yield store.resolve(wake)


def _eligible(db, cid, wake, place):
    if not life._GROUP_KEY.fullmatch(wake):
        return True
    scope, includes = life.group_compact_scope(wake)
    if scope.whole_room:
        return True
    row = db.execute('SELECT origins FROM fold_origin WHERE id=? AND place=?', (cid,place)).fetchone()
    if row:
        return all(includes(chat, mid) for chat,mid in json.loads(row[0]).items())
    # Only a real, source-free bootstrap belongs to its declared chat alone.
    # A rejected historical fold may have mixed transitive origins, none proved.
    item = db.execute('''SELECT json_extract(meta,'$.chat_id') FROM fold_legacy
                         WHERE id=? AND place=? AND json_extract(meta,'$.legacy')=1''', (cid,place)).fetchone()
    return bool(item and includes(item[0], None))


def _lookup(db, cid):
    # NULL = archive only, distinct from a proved but superseded fold (0).
    return db.execute('''SELECT f.place,f.presentable,b.meta FROM fold f CROSS JOIN fold_body b ON f.id=b.id
                         WHERE f.id=? UNION ALL SELECT place,NULL,meta FROM fold_legacy WHERE id=?''', (cid,cid)).fetchone()


def read(store, cid, chat):
    with source(store, cid, chat) as row:
        return row


@contextlib.contextmanager
def source(store, cid, chat, *, rewrite=False):
    """For a rewrite keep the exact source and scope stable through publication.

    Never take the state lock under the Store gate. A first lookup only chooses
    the lock domain; the second, inside the cut, owns the decision and bytes.
    """
    if not life._COMPACT_ID_RE.fullmatch(str(cid or '')):
        yield None
        return
    unrestricted = chat is None or str(chat) == 'all'
    if unrestricted or rewrite:
        with store.lock:
            store.check()
            row = _lookup(store.db,cid)
            if row and not unrestricted and store.resolve(chat) != row[0]:
                row = None
        if not row:
            yield None
            return
        if unrestricted:
            chat = row[0]
    guard = life._state_write_guard(row[0]) if rewrite else contextlib.nullcontext()
    scope = (routes.locked_read_scope(str(chat)) if rewrite and not unrestricted
             and life._GROUP_KEY.fullmatch(str(chat)) else contextlib.nullcontext())
    with guard, cut(store, chat) as place, scope:
        row = _lookup(store.db,cid)
        if not row or row[0] != place or (not unrestricted and not _eligible(store.db,cid,str(chat),place)):
            yield None
            return
        yield _sealed_source(store, row)


def _sealed_source(store, row):
    meta = json.loads(row[2])
    path = life.BASE / meta['path']
    if path.resolve() != path:
        return None
    seal = store.db.execute('SELECT size,digest FROM source WHERE path=?', (store._key(path),)).fetchone()
    if not seal:
        return None
    try:
        with path.open('rb') as handle:
            raw = handle.read(seal[0]+1)
    except OSError:
        return None
    if len(raw) != seal[0] or hashlib.sha256(raw).digest() != seal[1]:
        return None
    return meta, raw.decode('utf8'), bool(row[1]), row[1] is None


def _listing(db, place, scope, tier, since, limit):
    keys, args, kind = [], [], 'global'
    for column, value in [('place',place), ('scope',scope), ('tier',tier)]:
        if value is not None:
            keys.append(f'{column}=?')
            args.append(value)
            if column != 'tier':
                kind = 'local' if column == 'place' else 'scope'
    if scope is not None:
        # Filter before LIMIT. Old catalogues also indexed rejected historical
        # files under their declared chat, not a proved set of origins.
        keys.append("(EXISTS(SELECT 1 FROM fold_origin o WHERE o.id=fold_listing.id) "
                    "OR json_extract(record,'$.legacy')=1)")
    # Some archived historical intervals are inverted. Check the actual end
    # even when seeking recent starts, then add older intervals spanning since.
    if since:
        keys.append('last_ts>=?')
        args.append(since)
    keys.append('first_ts>=?')
    index = _index(kind,tier is not None,'first_ts')
    sql = 'SELECT first_ts,id FROM fold_listing INDEXED BY {} WHERE {} ORDER BY first_ts DESC,id DESC LIMIT ?'
    n = 0
    for row in db.execute(sql.format(index,' AND '.join(keys)), (*args,since,limit)):
        n += 1
        yield tuple(row)
    if since and n != limit:
        keys[-1] = 'first_ts<?'
        index = _index(kind,tier is not None,'last_ts')
        yield from map(tuple, db.execute(sql.format(index,' AND '.join(keys)), (*args,since,limit-n)))


def _rows(db, wake, place, tier, since, limit):
    if place is None or not life._GROUP_KEY.fullmatch(wake):
        return _listing(db,place,None,tier,since,limit)
    scope, includes = life.group_compact_scope(wake)
    if scope.whole_room:
        return _listing(db,place,None,tier,since,limit)
    scopes = {key for key, in db.execute('SELECT scope FROM fold_scopes WHERE place=?',(place,))
              if all(includes(k,None) for k in json.loads(key))}
    # True bootstrap files have no edges. Bind their sole origin to the declared chat.
    scopes.update(json.dumps([chat]) for chat, in db.execute('SELECT chat FROM route WHERE place=?',(place,))
                  if includes(chat,None))
    streams = [_listing(db,place,key,tier,since,limit) for key in scopes]
    mid = routes.topic_of(wake)
    if mid is not None:
        for cid, key, t, first, last in db.execute('''SELECT l.id,l.scope,l.tier,l.first_ts,l.last_ts
                FROM fold_opener o CROSS JOIN fold_listing l ON o.id=l.id WHERE o.place=? AND o.mid=?''',(place,mid)):
            if (key not in scopes and (tier is None or t == tier) and last >= since
                    and _eligible(db,cid,wake,place)):
                streams.append([(first,cid)])
    return heapq.merge(*streams,reverse=True)


def listing(store, chat, tier, since, limit):
    everything = chat is None or str(chat) == 'all'
    with (store.lock if everything else cut(store,chat)) as local:
        store.check()
        db = store.db
        place = None if everything else local
        tier = None if tier is None else int(tier)
        limit = int(limit) if limit and limit > 0 else -1
        rows = _rows(db,str(chat),place,tier,str(since or ''),limit)
        result = []
        for _, cid in itertools.islice(rows,limit if limit > 0 else None):
            bound, current, raw = db.execute('''SELECT l.place,f.presentable,l.record FROM fold_listing l
                    LEFT JOIN fold f ON f.id=l.id WHERE l.id=?''',(cid,)).fetchone()
            # Multi-room inventory never replays under the Gate; a pending
            # revision prevents treating that room's entries as current.
            archive_only = current is None
            if everything and current and life._GROUP_KEY.fullmatch(bound):
                peer = routes.room_of(bound)
                archive.check(store,peer)
                if db.execute('''SELECT 1 FROM archive_receipt INDEXED BY archive_replay
                                 WHERE peer=? AND pending=1 AND revision=1 LIMIT 1''',(peer,)).fetchone():
                    current = False
            result.append(dict(json.loads(raw),presentable=bool(current),archive_only=archive_only))
        return result[::-1]


def refold_plan(store, chat, tier, since, limit):
    """Manual dry run: historical rows in tier order; no global evidence builder."""
    everything = chat is None or str(chat) == 'all'
    with (store.lock if everything else cut(store,chat)) as place:
        store.check()
        filters, args = ['last_ts>=?', 'EXISTS(SELECT 1 FROM fold f WHERE f.id=fold_listing.id)'], [str(since or '')]
        if not everything:
            filters.append('place=?')
            args.append(place)
        if tier is not None:
            filters.append('tier=?')
            args.append(int(tier))
        index = _index('global' if everything else 'local', True, 'first_ts')
        rows = store.db.execute(f'''SELECT id,record FROM fold_listing INDEXED BY {index}
                WHERE {' AND '.join(filters)} ORDER BY tier,first_ts,id''', args)
        result = []
        for cid, raw in rows:
            row = json.loads(raw)
            if not everything and not _eligible(store.db,cid,str(chat),place):
                continue
            result.append((row['chat_id'],cid))
            if limit and len(result) == int(limit):
                break
        return result


def has_debt(db, place):
    return db.execute('SELECT 1 FROM fold_refresh WHERE place=? LIMIT 1',(place,)).fetchone() is not None


def note_receipt(store, row):
    # A claimed ID is a seed only. Never trust the list as a discharge order.
    meta = row.get('meta')
    ids = meta.get('stale_compact_ids') if isinstance(meta,dict) else None
    if isinstance(ids,list) and ids and isinstance(ids[0],str) and isinstance(row.get('chat_id'),str):
        _settle(store,row['chat_id'],ids[0])


def _settle(store, place, compact_id=None):
    snapshot = refresh_snapshot(store,place,compact_id,receipts_only=True)
    store.db.executemany('DELETE FROM fold_refresh WHERE place=? AND id=?',
                         ((place,cid) for cid in snapshot['resolved_stale']))
    if compact_id is not None:
        store.db.executemany('INSERT OR IGNORE INTO fold_refresh VALUES(?,?)',
                             ((place,cid) for cid in snapshot['unresolved_artifacts']))


def refresh_snapshot(store, place, compact_id=None, *, receipts_only=False):
    """Exact proof for open components, or one explicitly requested history.

    A paid group covers every current target with presentable replacements.
    Changing a winner therefore retires at least one more fold, seeding work
    again. A new stale root can also merge several paid groups. Follow all
    revisions of its logical leaves back to their stale ancestors to recover
    that whole component, not every previously paid history of this place.
    """
    db = store.db
    if compact_id is None:
        pending = [cid for cid, in db.execute('SELECT id FROM fold_refresh WHERE place=?',(place,))]
    else:
        pending = [cid for cid, in db.execute('''SELECT id FROM fold WHERE id=? AND place=?
                                                AND presentable=0''',(compact_id,place))]
    coverage, presentable, events, current = {}, {}, {}, set()
    candidates, ancestors, lineages = set(), set(), set()

    def descend(cid):
        origin, shown, raw = _lookup(db,cid)
        if origin != place:
            raise ValueError('foreign compact dependency')
        meta = json.loads(raw)
        coverage[cid] = (meta, '')
        if shown:
            presentable[cid] = coverage[cid]
        pending.extend(meta['source_compact_ids'])
        return meta

    while pending:
        cid = pending.pop()
        if cid in coverage:
            continue
        meta = descend(cid)
        work = []
        for eid in meta['source_event_ids']:
            if eid in events:
                continue
            raw, winner, peer, mid = db.execute('SELECT body,current,peer,mid FROM ev WHERE id=?',(eid,)).fetchone()
            events[eid] = json.loads(raw)
            if winner:
                current.add(eid)
            if mid is None:
                work.append(('event',eid))
            elif (peer,mid) not in lineages:
                lineages.add((peer,mid))
                work.extend(('event',other) for other, in db.execute('''SELECT id FROM ev
                    INDEXED BY archive_life WHERE peer=? AND mid=? AND mid IS NOT NULL''',(peer,mid)))
                row = db.execute('''SELECT id,body FROM ev INDEXED BY ev_winner
                    WHERE peer=? AND mid=? AND current=1 AND unprovable=0''',(peer,mid)).fetchone()
                if row:
                    current.add(row[0])
                    events[row[0]] = json.loads(row[1])
        while work:
            for parent, shown in db.execute('''SELECT f.id,f.presentable FROM fold_edge e
                    CROSS JOIN fold f ON f.id=e.parent WHERE e.kind=? AND e.source=? AND f.place=?''',
                    (*work.pop(),place)):
                if parent not in ancestors:
                    ancestors.add(parent)
                    if shown:
                        candidates.add(parent)
                    else:
                        pending.append(parent)
                    work.append(('fold',parent))
    # A presentable candidate may also cover unrelated leaves. They determine
    # ordering, but must not connect otherwise independent stale components.
    pending.extend(candidates)
    while pending:
        cid = pending.pop()
        if cid not in coverage:
            descend(cid)

    def receipts(groups):
        for key in groups:
            for body, in db.execute('''SELECT body FROM ev INDEXED BY life_receipt
                    WHERE chat=? AND json_extract(body,'$.source_id')=?
                      AND json_extract(body,'$.kind')='memory_compact_refresh' ''',(place,key)):
                row = json.loads(body)
                if proof.event_row_indexable(row):
                    yield row

    evidence = dict(events=events,current_event_ids=current,places=store.bindings)
    snapshot = life._refresh_from_graphs(place, evidence, presentable, coverage,
                                         receipts=receipts, receipts_only=receipts_only)
    _, _, covered, shown, _ = _metrics(db,place)
    snapshot.update(covered_count=covered,presentable_count=shown)
    if compact_id is None:
        snapshot['resolved_count'] = covered-shown-len(snapshot['unresolved_artifacts'])
    return snapshot
