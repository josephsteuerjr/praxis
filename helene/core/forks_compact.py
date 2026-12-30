"""Rolling Telegram folds over the current cut, under the Life and Store gates.

Publication adds only uncovered winners to one proved, current predecessor.
No new event can occur below that predecessor: all its leaves are covered.
An edit retires every containing node before a reader can elect a predecessor.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import forks_events as events
import forks_runtime
import memory_life as life
import memory_provenance as proof
import telegram_routes as routes


def init(db):
    # Index the actual origins, not the mutable name of a once-merged place.
    db.execute('''CREATE TABLE IF NOT EXISTS fold_origin(
        id TEXT PRIMARY KEY, place TEXT, origins TEXT, scope TEXT, last_epoch REAL,
        first_epoch REAL, tier INTEGER, n INTEGER, visible INTEGER)''')
    db.execute('CREATE INDEX IF NOT EXISTS origin_latest ON fold_origin(place,scope,last_epoch,id) WHERE visible=1')
    db.execute('CREATE INDEX IF NOT EXISTS origin_recent ON fold_origin(place,scope,first_epoch,id) WHERE visible=1')
    db.execute('CREATE INDEX IF NOT EXISTS origin_widest ON fold_origin(place,scope,n,tier,first_epoch,id) WHERE visible=1')
    db.execute('CREATE TABLE IF NOT EXISTS fold_scopes(place TEXT, scope TEXT, n INTEGER, PRIMARY KEY(place,scope)) WITHOUT ROWID')
    db.execute('CREATE TABLE IF NOT EXISTS fold_opener(place TEXT, mid INTEGER, id TEXT, PRIMARY KEY(place,mid,id)) WITHOUT ROWID')
    db.execute('''CREATE TRIGGER IF NOT EXISTS scope_visibility AFTER UPDATE OF visible ON fold_origin
                  BEGIN UPDATE fold_scopes SET n=n+new.visible-old.visible
                  WHERE place=new.place AND scope=new.scope; END''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS origin_visibility AFTER UPDATE OF presentable,shown_parents ON fold
                  BEGIN UPDATE fold_origin SET visible=(new.presentable=1 AND new.shown_parents=0)
                  WHERE id=new.id; END''')


def index(db, place, meta):
    # Per origin, keep the sole message id or null if multiple. A topic opener
    # can belong to the topic even when it was logged under the parent key.
    origins = {}
    def add(chat, mid):
        if chat in origins and origins[chat] != mid:
            mid = None
        origins[chat] = mid
    cid = meta['id']
    for chat, mid in db.execute('''SELECT e.chat,e.mid FROM fold_edge x CROSS JOIN ev e ON e.id=x.source
                                  WHERE x.parent=? AND x.kind='event' ''', (cid,)):
        add(chat, mid)
    for child in meta['source_compact_ids']:
        packed, = db.execute('SELECT origins FROM fold_origin WHERE id=?',(child,)).fetchone()
        for k, v in json.loads(packed).items():
            add(k,v)
    packed = json.dumps(origins,sort_keys=True)
    scope = json.dumps(sorted(origins))
    db.execute('''INSERT INTO fold_origin SELECT id,place,?,?,last_epoch,first_epoch,tier,event_count,
                  presentable=1 AND shown_parents=0 FROM fold WHERE id=?''',(packed,scope,cid))
    db.execute('''INSERT INTO fold_scopes SELECT place,scope,visible FROM fold_origin WHERE id=?
                  ON CONFLICT(place,scope) DO UPDATE SET n=n+excluded.n''',(cid,))
    db.executemany('INSERT INTO fold_opener VALUES(?,?,?)',
                   ((place,mid,cid) for mid in set(origins.values()) if mid is not None))


def _restricted(db,place,wake,scope,includes):
    if scope.whole_room or (includes(place,None) and not db.execute(
            'SELECT 1 FROM route WHERE place=? AND chat<>? LIMIT 1',(place,place)).fetchone()):
        return None
    selected = {k:n for k,n in db.execute('SELECT scope,n FROM fold_scopes WHERE place=?',(place,))
                if n and all(includes(chat,None) for chat in json.loads(k))}
    extra = []
    topic = routes.topic_of(wake)
    if topic is not None:
        for cid,packed,key in db.execute('''SELECT f.id,f.origins,f.scope FROM fold_opener o
                CROSS JOIN fold_origin f ON f.id=o.id WHERE o.place=? AND o.mid=? AND f.visible=1''',(place,topic)):
            if key not in selected and all(includes(k,v) for k,v in json.loads(packed).items()):
                extra.append(cid)
    return selected,extra


def scoped_summary(store,place,wake,budget):
    import heapq
    import forks_folds as graph
    db = store.db
    scope,includes = life.group_compact_scope(wake)
    restricted = _restricted(db,place,wake,scope,includes)
    if restricted is None:
        return graph.summary(db,place,budget)
    selected,extra = restricted
    candidates,streams = [],[]
    for key in selected:
        top = db.execute('''SELECT n,tier,first_epoch,id FROM fold_origin INDEXED BY origin_widest
                WHERE place=? AND scope=? AND visible=1 ORDER BY n DESC,tier DESC,first_epoch DESC,id DESC LIMIT 1''',(place,key)).fetchone()
        candidates.append(tuple(top))
        rows = db.execute('''SELECT first_epoch,id FROM fold_origin INDEXED BY origin_recent
                WHERE place=? AND scope=? AND visible=1 ORDER BY first_epoch DESC,id DESC''',(place,key))
        streams.append(map(tuple,rows))
    for cid in extra:
        row = tuple(db.execute('SELECT n,tier,first_epoch,id FROM fold_origin WHERE id=?',(cid,)).fetchone())
        candidates.append(row)
        streams.append([row[-2:]])
    if not candidates:
        return ''
    remaining = graph._budget(budget)-len(life._CONTINUITY_WARNING)-2
    if remaining <= 0:
        return life._CONTINUITY_WARNING[:graph._budget(budget)]
    def item(cid):
        return cid, db.execute('SELECT block_chars FROM fold WHERE id=?',(cid,)).fetchone()[0]
    newest = (item(cid) for _,cid in heapq.merge(*streams,reverse=True))
    keys = life._summary_keep(item(max(candidates)[-1]),newest,remaining)
    kept = {cid:graph._read_block(db,cid,remaining) for cid in keys}
    return life.render_context_summary(kept,max_chars=budget,frontier_size=sum(selected.values())+len(extra))


def _previous(store, place, wake, scope, includes):
    db = store.db
    restricted = _restricted(db,place,wake,scope,includes)
    if restricted is None:
        latest = db.execute('''SELECT last_epoch,id FROM fold INDEXED BY fold_latest
            WHERE place=? AND presentable=1 AND shown_parents=0 ORDER BY last_epoch DESC,id DESC LIMIT 1''',
                            (place,)).fetchone()
    else:
        keys,extra = restricted
        tips = [tuple(db.execute('''SELECT last_epoch,id FROM fold_origin INDEXED BY origin_latest
                WHERE place=? AND scope=? AND visible=1 ORDER BY last_epoch DESC,id DESC LIMIT 1''',
                (place,key)).fetchone()) for key in keys]
        tips.extend(tuple(db.execute('SELECT last_epoch,id FROM fold_origin WHERE id=?',(cid,)).fetchone()) for cid in extra)
        latest = max(tips,default=None)
    if not latest:
        return None
    return predecessor(store, place, latest[1])


def predecessor(store, place, cid):
    db = store.db
    meta = json.loads(db.execute('SELECT meta FROM fold_body WHERE id=?',(cid,)).fetchone()[0])
    if not proof.same_conversation(meta['chat_id'],place,life.bindings()):
        # A mutable display route is not evidence of a historical fold binding.
        return None
    path = life.BASE / meta['path']
    digest, = db.execute('SELECT digest FROM source WHERE path=?',(store._key(path),)).fetchone()
    raw = path.read_bytes()
    if hashlib.sha256(raw).digest() != digest:
        raise ValueError('changed predecessor')
    text = raw.decode('utf8')
    return dict(id=cid, recap=life._compact_recap(text), open_threads=life._compact_section(text,'Открытые нити'),
                sha256=digest.hex(), **{k:meta[k] for k in ('event_count','first_ts','last_ts','tier','depth','continued')})


def view(store, wake, place, *, botapi_account=None, revisions=None):
    import forks_botapi
    if botapi_account is not None:
        return forks_botapi.view(store, wake, place, botapi_account, revisions)
    if forks_botapi.present(store.db, place):
        # Never roll a profile-specific predecessor into an MTProto fold.
        return {}, None, life.group_compact_scope(wake)[0], 0
    import forks_archive
    peer = routes.room_of(wake)
    forks_archive.check(store,peer)
    forks_archive._replay(store,peer)
    scope, includes = life.group_compact_scope(wake)
    hot = events.hot(store.db, place)
    lineage = {mid:(eid,) for mid,eid in store.db.execute('''SELECT mid,id FROM ev INDEXED BY ev_hot
          WHERE place=? AND peer=? AND current=1 AND covered=0 AND mid IS NOT NULL''',(place,peer))}
    rows = life._group_rows(hot,lineage,includes)
    # Never offer the old Life half of a dispute as uncontested fold input.
    for mid, in store.db.execute('SELECT DISTINCT mid FROM archive_receipt '
            'WHERE peer=? AND revision=4', (peer,)):
        if mid in rows and forks_archive.disputed(store.db, peer, mid):
            del rows[mid]
    previous = _previous(store,place,wake,scope,includes)
    if previous:
        import frame_epoch
        if previous['id'] in frame_epoch._disputed_folds(store.db, peer):
            previous = None
    return rows, previous, scope, len(hot)


def _prove(store, rows):
    # Seek only the exact originals she read. Reuse each open day for the batch.
    from contextlib import ExitStack
    with ExitStack() as stack:
        files = {}
        for row in rows:
            day,offset,size,digest = store.db.execute('SELECT day,offset,size,digest FROM locator WHERE id=?',
                                                      (row['id'],)).fetchone()
            if day not in files:
                files[day] = stack.enter_context((life.EVENTS_DIR/day).open('rb'))
            stream = files[day]
            stream.seek(offset)
            raw = stream.read(size)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError('selection source changed')
            event = json.loads(raw)
            if event['id'] != row['id'] or event['text'] != row['line'] or not proof.event_row_indexable(event):
                raise ValueError('unproved event')


def apply(store, wake, selection, payload, summary, *, revisions=None):
    place = payload['place']
    def refuse(reason, **facts):
        return life._group_refusal(reason,folded=0,retained_text=summary,**facts)
    with life._state_write_guard(place), store.lock:
        store.check(wake)
        try:
            numbered, previous, scope, hot = view(
                store, wake, place, botapi_account=payload.get('botapi_account'), revisions=revisions)
            inputs = [r for m,r in numbered.items() if payload['from_id'] <= m <= payload['to_id']]
            if not inputs or inputs != payload['inputs'] or payload.get('projection') != store.incarnation:
                return refuse('state_changed')
            if previous != payload.get('previous_compact'):
                return refuse('previous_compact_changed' if payload.get('previous_compact') else 'state_changed')
            _prove(store,inputs)
            ids = [r['id'] for r in inputs]
            times = [r['ts'] for r in inputs]
            if previous:
                times.extend([previous['first_ts'],previous['last_ts']])
            prior = previous or {}
            with tempfile.TemporaryDirectory(prefix='.compact-proof-',dir=life.LIFE_DIR) as private:
                staged = Path(private)/'candidate'
                meta = life._write_compact(place,{'summary':summary},tier=prior.get('tier',1),
                    depth=prior.get('depth',0)+1, source_events=ids,
                    source_compacts=[previous['id']] if previous else [],
                    event_count=len(inputs)+prior.get('event_count',0),continued=True,
                    first_ts=min(times),last_ts=max(times),staged_at=staged,
                    inherited_open_threads=prior.get('open_threads',''))
                target = life.BASE/meta['path']
                target.parent.mkdir(parents=True,exist_ok=True)
                parsed, recap = life._read_compact_candidate(target,place,staged_at=staged)
                raw = staged.read_bytes()
                _, indexed = proof._compact_file_index(target,life.MEM_DIR,text=raw.decode('utf8'))
                if parsed != meta or indexed.get(meta['id']) != meta or recap != summary:
                    return refuse('compact_readback_failed')
                if any(not proof.same_conversation(r['chat'],place,life.bindings()) for r in inputs):
                    return refuse('room_scope_changed')
                with routes.locked_read_scope(wake) as current:
                    if current != scope:
                        return refuse('room_scope_changed')
                    store.published(place,target,staged,expected=raw)
        except forks_runtime.LinkedButUnconfirmed:
            return life._group_refusal('linked_reconciliation_required', linked=True,
                compact_id=meta['id'],path=meta['path'],retained_text=summary)
        except (ValueError,OSError,RuntimeError) as exc:
            life.log.warning('fold proof unavailable: %s',type(exc).__name__)
            return refuse('compact_evidence_unavailable')
        result = dict(ok=True,folded=len(ids),compact_id=meta['id'],path=meta['path'],source_ids=ids,
            hot=hot-len(ids),recap=summary, surface='episodic_memory_not_current_tool_history',
            remaining=len(numbered)-len(ids),from_id=payload['from_id'],to_id=payload['to_id'])
        if previous:
            result.update(merged_compact_id=previous['id'],history_preserved=True)
        try:
            life._write_episodes(place,meta['id'],sorted(inputs,key=lambda r:r['ts']),[],True)
            life.append_event('memory_compact',chat_id=place,text=f"Author → {meta['id']}",
                source='acting_agent',refs=ids,meta={'compact_id':meta['id'],'tier':meta['tier'],'selection':selection})
        except Exception:
            life.log.exception('published compact; secondary evidence incomplete')
            result['receipt_incomplete'] = True
        return result
