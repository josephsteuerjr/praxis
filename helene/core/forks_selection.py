"""Explicit Life selection. Only the journal and original Life bytes are canonical.

A replace names one resolved place; revoke names a single connected component
(never strand a claim without its objection). Edges name exact versions. An
explicit follow_current selection tracks *unlinked* Telegram objects instead;
it follows only in the same place, and never transfers an asserted edge to an
edit. Startup replays the ledger; cooperating writers share the Store gate.
No ad hoc file writer is supported while any Store is open.

No auto scan of Life, the selected corpus, manual FTS or embeddings. The
bounded lexical probe is a suggestion, not proof of absence. The manual cache
may have holes. Neither its text nor its edges are returned to the caller.
"""
from __future__ import annotations
import frame_language

from collections import Counter, defaultdict
from hashlib import sha256
import json
import logging
import os
import re
import sqlite3
import stat

import forks_history as history
from forks_recall import Episode, Recall, _RELATIONS, _WORD
import memory_provenance as proof


def frame_head():
    return '# ' + frame_language.text('present.archive.hint') + '\n'


_SCHEMA = 'life.selection.v1'


def init(db):
    # No recursive sibling scans: an immutable packet has a direct member index.
    for ddl in (
        'TABLE IF NOT EXISTS selection_head (id INTEGER PRIMARY KEY, size, digest, stamp)',
        '''TABLE IF NOT EXISTS selection_item (
            eid TEXT PRIMARY KEY, place TEXT NOT NULL, version TEXT NOT NULL,
            packet TEXT NOT NULL, edges TEXT NOT NULL) WITHOUT ROWID''',
        'INDEX IF NOT EXISTS selection_members ON selection_item(place,packet,eid)',
        '''TABLE IF NOT EXISTS selection_grant (
            place TEXT, eid TEXT, packet TEXT NOT NULL, PRIMARY KEY(place,eid)) WITHOUT ROWID''',
        'INDEX IF NOT EXISTS selection_grants_of ON selection_grant(place,packet)',
        '''TABLE IF NOT EXISTS selection_track (
            peer TEXT, mid INTEGER, place TEXT, anchor TEXT, PRIMARY KEY(peer,mid,place),
            UNIQUE(place,anchor)) WITHOUT ROWID''',
        '''TABLE IF NOT EXISTS selection_term (
            place TEXT, word TEXT, eid TEXT, PRIMARY KEY(place,word,eid)) WITHOUT ROWID''',
        'INDEX IF NOT EXISTS selection_terms_of ON selection_term(eid,place)',
        '''TABLE IF NOT EXISTS selection_link (
            place TEXT, src TEXT, sv TEXT, relation TEXT, dst TEXT, dv TEXT,
            PRIMARY KEY(place,src,sv,relation,dst,dv)) WITHOUT ROWID''',
        'INDEX IF NOT EXISTS selection_back ON selection_link(place,dst,dv)',
    ):
        db.execute('CREATE ' + ddl)


def _manual(store):
    if getattr(store, '_manual_error', False):
        raise RuntimeError('manual cache unavailable; reconcile on restart')
    if store.recall is None:
        directory = os.environ.get('PRAXIS_FORKS_MINILM_DIR')
        if directory:
            from forks_recall import LazyMiniLM
            model = LazyMiniLM(directory)
            store.recall = Recall(store.path.with_suffix('.vectors.sqlite3'),
                                  encode=model, model=model.model)
        else:
            store.recall = Recall(store.path.with_suffix('.recall.sqlite3'))
        store._own_recall = True
    return store.recall


def _prepare(store, chat, action, query, mode, *, replay=False):
    """No native inference under Life, archive or route locks. Recheck on return."""
    if action != 'similar' and not (action == 'search' and mode in ('hybrid', 'vector') and query.strip()):
        return {}
    if getattr(store.recall, 'encode', None) is None:
        return {}
    with history.scope(store, chat, replay=replay) as view:
        _check(store, view.place)
        recall = _manual(store)
    text = query if action == 'search' else None
    return dict(prepared=recall.prepare('room:' + view.place, text, gate=store.lock))


def _cache(store, operation, *args, **kwargs):
    """A broken manual cache must neither suppress hints nor block Life writes."""
    if getattr(store, '_manual_error', False):
        return
    try:
        getattr(_manual(store), operation)(*args, **kwargs)
    except (sqlite3.Error, OSError, ValueError, RuntimeError, ImportError) as exc:
        store._manual_error = True
        logging.getLogger('praxis-life').warning('Manual room search unavailable until restart (%s)',
                                                 type(exc).__name__)


def close(store):
    if getattr(store, '_own_recall', False):
        store.recall.close()
        store.recall = None
        store._own_recall = False


def _ledger(store):
    return store.root / '.state' / 'forks-selection.jsonl'


def _stamp(path):
    try:
        st = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return ''
    if not stat.S_ISREG(st.st_mode):
        raise ValueError('invalid selection journal')
    return json.dumps([st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns])


def _head(store):
    return store.db.execute('SELECT size,digest,stamp FROM selection_head WHERE id=1').fetchone()


def _check(store, place):
    store.check(place)
    if store.resolve(place) != place:
        raise ValueError('expected a resolved Life place')
    peer = place.partition('__topic__')[0]
    if peer.startswith('-') and peer[1:].isdigit():
        import forks_archive
        forks_archive.check(store, peer)
    head = _head(store)
    if head is None or head['stamp'] != _stamp(_ledger(store)):
        raise RuntimeError('selection journal changed; restart to reconcile')
    return head


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _publish(store, place, operation, body, head):
    """Last step of a validated change. A crash leaves detectable journal drift.

    On restart replay exact complete extra rows; never guess at a torn tail.
    """
    path = _ledger(store)
    line = (_json([_SCHEMA, head['digest'], place, operation, body]) + '\n').encode()
    flags = os.O_APPEND | os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, 'a+b') as out:
        if out.seek(0, os.SEEK_END) != head['size']:
            raise RuntimeError('selection journal size changed')
        out.write(line)
        out.flush()
        os.fsync(out.fileno())
        out.seek(head['size'])
        if out.read(len(line)+1) != line:
            raise RuntimeError('ambiguous selection append')
    if os.name == 'posix' and head['size'] == 0:
        parent = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    store.db.execute('UPDATE selection_head SET size=?,digest=?,stamp=? WHERE id=1',
                     (head['size'] + len(line), sha256(line).hexdigest(), _stamp(path)))
    if operation not in ('connect', 'disconnect'):
        store._bump(place)
    store._ready()


def _original(store, place, eid, version=None, *, current=True):
    """Point-read the exact source line, even for a folded message."""
    row = store.db.execute('''SELECT e.current,e.body,l.* FROM ev e JOIN locator l ON l.id=e.id
        WHERE e.id=? AND e.place=? AND e.unprovable=0''', (eid, place)).fetchone()
    if not row or (current and not row['current']) or (version is not None and row['digest'] != version):
        return None
    day = row['day']
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl', day):
        raise ValueError('invalid Life source day')
    path = store.root / 'life' / 'events' / day
    with path.open('rb') as stream:
        stream.seek(row['offset'])
        raw = stream.read(row['size'])
    if len(raw) != row['size'] or sha256(raw).hexdigest() != row['digest'] or not raw.endswith(b'\n'):
        raise RuntimeError('Life source bytes changed')
    event = json.loads(raw)
    if (event['id'] != eid or event != json.loads(row['body']) or
            event['kind'] != 'conversation_message' or not proof.event_row_indexable(event) or
            not history._allowed(event, place)):
        return None
    return event, row['digest']


def _packets(entries):
    """Group once at explicit publication, not on the first read after a change."""
    graph = defaultdict(set)
    by_id = {}
    for eid, ver, links in entries:
        if (not isinstance(eid, str) or eid in by_id or not re.fullmatch('[0-9a-f]{64}', ver)):
            raise ValueError('invalid or duplicate selection')
        by_id[eid] = [eid, ver, links]
        for relation, target in links:
            if relation not in _RELATIONS or not isinstance(target, str):
                raise ValueError('invalid Life link')
            graph[eid].add(target)
            graph[target].add(eid)
    if not graph.keys() <= by_id.keys():
        raise ValueError('all related sources must be in scope')
    seen = set()
    for root in sorted(by_id):
        if root in seen:
            continue
        component = []
        todo = [root]
        while todo:
            here = todo.pop()
            if here not in seen:
                seen.add(here)
                component.append(by_id[here])
                todo.extend(graph[here] - seen)
        yield root, component


def _winner(db, peer, mid, place):
    row = db.execute('''SELECT id FROM ev INDEXED BY ev_winner
        WHERE peer=? AND mid=? AND current=1 AND place=?''', (peer, mid, place)).fetchone()
    return row[0] if row else None


def _put(store, place, packet, rows, *, restoring=False):
    """Rows have already been proved together; all or none are published."""
    episodes = []
    terms = set()
    db = store.db
    versions = {eid: ver for eid, ver, _, _ in rows}
    for eid, version, links, event in rows:
        edges = tuple(sorted({(kind, 'life:' + target, versions[target]) for kind, target in links}))
        item = (eid, place, version, packet, _json(edges))
        terms.update(_WORD.findall(event['text'].lower()))
        previous = db.execute('SELECT * FROM selection_item WHERE eid=?', (eid,)).fetchone()
        if previous and not restoring:
            raise ValueError('already selected; revoke the old packet first')
        if previous is None or tuple(previous) != item:
            db.execute('INSERT OR REPLACE INTO selection_item VALUES(?,?,?,?,?)', item)
        episodes.append(Episode('life:' + eid, version, event['text'], 'room:' + place, edges))
    # Index the root eid once per word, not once per matching member. Otherwise
    # a single giant discussion could crowd all independent matches out of top-k.
    if not restoring or {r[0] for r in db.execute(
            'SELECT word FROM selection_term WHERE place=? AND eid=?', (place, packet))} != terms:
        db.execute('DELETE FROM selection_term WHERE place=? AND eid=?', (place, packet))
        db.executemany('INSERT INTO selection_term VALUES(?,?,?)', ((place, word, packet) for word in terms))
    return episodes


def _track(store, place, anchor, peer, mid, *, restoring=False):
    eid = _winner(store.db, peer, mid, place)
    source = _original(store, place, eid) if eid else None
    if not source:
        return []
    event, version = source
    return _put(store, place, anchor, [(eid, version, [], event)], restoring=restoring)


def _install(store, place, packet, entries, track, *, restoring=False):
    db = store.db
    for eid, _, _ in entries:
        grant = db.execute('SELECT packet FROM selection_grant WHERE place=? AND eid=?', (place,eid)).fetchone()
        if grant and not restoring:
            raise ValueError('revoke the old selection before extending')
        if not grant or grant[0] != packet:
            db.execute('INSERT OR REPLACE INTO selection_grant VALUES(?,?,?)', (place, eid, packet))
    if track:
        if len(entries) != 1 or entries[0][2]:
            raise ValueError('follow_current cannot rebind explicit links')
        anchor, ver, _ = entries[0]
        source = _original(store, place, anchor, ver, current=False)
        if source is None:
            return []
        key = proof.telegram_message_key(source[0])
        if not key:
            raise ValueError('follow_current needs Telegram identity')
        db.execute('INSERT OR IGNORE INTO selection_track VALUES(?,?,?,?)', (*key, place, anchor))
        existing = db.execute('SELECT anchor FROM selection_track WHERE peer=? AND mid=? AND place=?',
                              (*key, place)).fetchone()
        if not existing or existing[0] != anchor:
            raise ValueError('ambiguous selection tracking')
        return _track(store, place, anchor, *key, restoring=restoring)
    rows = []
    for eid, version, links in entries:
        source = _original(store, place, eid, version)
        if not source:
            return []  # one expired objection invalidates just its packet
        rows.append((eid, version, links, source[0]))
    return _put(store, place, packet, rows, restoring=restoring)


def restore(store):
    """Startup only. Validate even overwritten ledger history before serving."""
    db = store.db
    path = _ledger(store)
    previous = _head(store)
    prefix_checked = not previous or previous['size'] == 0
    initial = _stamp(path)
    groups = defaultdict(dict)
    annotations = set()
    recovered_places = set()
    size, digest = 0, ''
    if initial:
        with path.open('rb') as stream:
            for raw in stream:
                row = json.loads(raw)
                if not isinstance(row, list) or len(row) != 5 or (_json(row)+'\n').encode() != raw:
                    raise ValueError('incomplete or noncanonical selection journal')
                schema, prev, place, op, body = row
                if schema != _SCHEMA or prev != digest or not isinstance(place, str):
                    raise ValueError('inconsistent selection journal')
                if op in ('pin', 'track', 'add_pin', 'add_track'):
                    if not op.startswith('add_'):
                        groups[place] = {}
                    for root, entries in _packets(body):
                        if root in groups[place]:
                            raise ValueError('duplicate packet')
                        groups[place][root] = (entries, op.endswith('track'))
                elif op == 'revoke' and body in groups[place]:
                    del groups[place][body]
                elif op in ('connect', 'disconnect'):
                    edge = _edge(place, *body)
                    if op == 'connect':
                        annotations.add(edge)
                    else:
                        annotations.remove(edge)
                else:
                    raise ValueError('unknown selection operation')
                if previous and size >= previous['size'] and op not in ('connect', 'disconnect'):
                    recovered_places.add(place)
                size += len(raw)
                digest = sha256(raw).hexdigest()
                if previous and size == previous['size'] and digest == previous['digest']:
                    prefix_checked = True
    if not prefix_checked or _stamp(path) != initial:
        raise RuntimeError('lost or changed selection journal')
    existing = set(map(tuple, db.execute('SELECT * FROM selection_link')))
    db.executemany(_DELETE_LINK, existing - annotations)
    db.executemany(_INSERT_LINK, annotations - existing)
    for place, anchor in db.execute('SELECT place,anchor FROM selection_track').fetchall():
        record = groups[place].get(anchor)
        if not record or not record[1] or not _original(store, place, anchor, record[0][0][1], current=False):
            db.execute('DELETE FROM selection_track WHERE place=? AND anchor=?', (place, anchor))
    leftover = set(r[0] for r in db.execute('SELECT eid FROM selection_item'))
    grants = set(map(tuple, db.execute('SELECT place,eid FROM selection_grant')))
    for place, packets in groups.items():
        for root, (entries, tracking) in packets.items():
            for eid, _, _ in entries:
                grants.discard((place, eid))
            for episode in _install(store, place, root, entries, tracking, restoring=True):
                leftover.discard(episode.address[5:])
    db.executemany('DELETE FROM selection_grant WHERE place=? AND eid=?', grants)
    db.executemany('DELETE FROM selection_item WHERE eid=?', ((key,) for key in leftover))
    db.execute('''DELETE FROM selection_term WHERE NOT EXISTS (SELECT 1 FROM selection_item s
                  WHERE s.place=selection_term.place AND s.packet=selection_term.eid)''')
    def episodes():
        for eid, place, version, links, body in db.execute('''SELECT s.eid,s.place,s.version,s.edges,e.body
                FROM selection_item s CROSS JOIN ev e ON e.id=s.eid'''):
            yield Episode('life:' + eid, version, json.loads(body)['text'], 'room:' + place,
                          tuple(map(tuple, json.loads(links))))
    _cache(store, 'reconcile_rooms', episodes())
    for place in recovered_places:
        store._bump(place)
    db.execute('INSERT OR REPLACE INTO selection_head VALUES(1,?,?,?)', (size, digest, initial))


_INSERT_LINK = 'INSERT INTO selection_link VALUES(?,?,?,?,?,?)'
_DELETE_LINK = 'DELETE FROM selection_link WHERE (place,src,sv,relation,dst,dv)=(?,?,?,?,?,?)'


def _edge(place, address, version, relation, target, target_version):
    if (relation not in _RELATIONS or address == target or
            not all(x.startswith('life:') and len(x) > 5 for x in (address,target)) or
            not all(re.fullmatch('[0-9a-f]{64}', v) for v in (version,target_version))):
        raise ValueError('expected distinct versioned Life endpoints')
    return place, address, version, relation, target, target_version


def annotate(store, chat, action, address, version, relation, target, target_version):
    """A manual interpretation, not a selection grant. No effect on automatic recall."""
    if action not in ('connect','disconnect'):
        raise ValueError('unknown link operation')
    with history.scope(store, chat) as view, store.transaction():
        head = _check(store, view.place)
        edge = _edge(view.place, address, version, relation, target, target_version)
        if (not history.open_source(store, view, address, version) or
                not history.open_source(store, view, target, target_version)):
            return dict(ok=False, reason='source_missing_changed_or_withdrawn')
        store.db.execute("UPDATE control SET status='loading'")
        sql = 'INSERT OR IGNORE INTO selection_link VALUES(?,?,?,?,?,?)' if action == 'connect' else _DELETE_LINK
        changed = store.db.execute(sql, edge).rowcount == 1
        if not changed:
            store._ready()
        else:
            _publish(store, view.place, action, edge[1:], head)
        return dict(ok=True, changed=changed, connected=action=='connect', automatic=False)


def follow(store, view, address, version):
    """Resolve both ends again under the same scope; never reattach after edits."""
    _check(store, view.place)
    if not history.open_source(store, view, address, version):
        return None
    rows = []
    for direction, sql in (
            ('incoming','SELECT src,sv,relation FROM selection_link WHERE place=? AND dst=? AND dv=?'),
            ('outgoing','SELECT dst,dv,relation FROM selection_link WHERE place=? AND src=? AND sv=?')):
        for dest, ver, kind in store.db.execute(sql+' ORDER BY 1,2,3',(view.place,address,version)):
            hit = history.open_source(store, view, dest, ver)
            if hit:
                rows.append(dict(hit, direction=direction, relation=kind))
    return rows


def _withdraw(store, place, packet):
    db = store.db
    ids = [r[0] for r in db.execute('SELECT eid FROM selection_item WHERE place=? AND packet=?',
                                   (place, packet))]
    db.execute('DELETE FROM selection_term WHERE place=? AND eid=?', (place, packet))
    db.execute('DELETE FROM selection_item WHERE place=? AND packet=?', (place, packet))
    for eid in ids:
        _cache(store, 'delete', 'life:' + eid, visibility='room:' + place)


def invalidate(store, lost_ids):
    """In the owning Life transaction, after indexed election and locator insert."""
    db = store.db
    for eid in lost_ids:
        item = db.execute('SELECT place,packet FROM selection_item WHERE eid=?', (eid,)).fetchone()
        if item:
            _withdraw(store, *item)
        # Track by stable peer/message even across a temporarily invisible winner.
        tracked = db.execute('''SELECT t.place,t.anchor,t.peer,t.mid FROM ev e
            CROSS JOIN selection_track t ON t.peer=e.peer AND t.mid=e.mid WHERE e.id=?''', (eid,)).fetchall()
        for place, anchor, peer, mid in tracked:
            episodes = _track(store, place, anchor, peer, mid)
            if episodes:
                _cache(store, 'put_many', episodes, defer_vectors=True)


def select(store, place, selection, *, follow_current=False):
    """Replace one reviewed scope. Iterable of (Life id, [(relation, target id)])."""
    _change(store, place, selection, follow_current, replace=True)


def extend(store, place, selection, *, follow_current=False):
    """Add disjoint packets. To replace a packet, revoke it first."""
    _change(store, place, selection, follow_current, replace=False)


def _change(store, place, selection, follow_current, *, replace):
    with store.transaction():
        head = _check(store, place)
        entries = []
        for eid, links in selection:
            original = _original(store, place, eid)
            if not original:
                raise ValueError('unavailable selection')
            entries.append([eid, original[1], sorted(set(tuple(link) for link in links))])
        packets = list(_packets(entries))
        db = store.db
        db.execute("UPDATE control SET status='loading'")
        if replace:
            for table in ('selection_grant', 'selection_track', 'selection_term', 'selection_item'):
                db.execute('DELETE FROM ' + table + ' WHERE place=?', (place,))
        episodes = []
        for packet, members in packets:
            episodes.extend(_install(store, place, packet, members, follow_current))
        if replace:
            _cache(store, 'replace', episodes, visibility='room:' + place, defer_vectors=True)
        else:
            _cache(store, 'put_many', episodes, defer_vectors=True)
        op = ('track' if follow_current else 'pin')
        _publish(store, place, op if replace else 'add_' + op, entries, head)


def revoke(store, place, eid):
    """Withdraw one dependency group, by a current member or its tracked anchor."""
    with store.transaction():
        head = _check(store, place)
        db = store.db
        row = db.execute('''SELECT packet FROM selection_item WHERE place=? AND eid=? UNION ALL
            SELECT packet FROM selection_grant WHERE place=? AND eid=?''',
                         (place, eid, place, eid)).fetchone()
        if row is None:
            return False
        packet = row[0]
        db.execute("UPDATE control SET status='loading'")
        _withdraw(store, place, packet)
        db.execute('DELETE FROM selection_grant WHERE place=? AND packet=?', (place, packet))
        db.execute('DELETE FROM selection_track WHERE place=? AND anchor=?', (place, packet))
        _publish(store, place, 'revoke', packet, head)
        return True


def _packet_id(db, place, address, version):
    if not address.startswith('life:'):
        return None
    row = db.execute('''SELECT packet FROM selection_item
        WHERE eid=? AND place=? AND version=?''', (address[5:], place, version)).fetchone()
    return row[0] if row else None


def _pending(db, key):
    import forks_archive
    return forks_archive.disputed(db, *key) or db.execute('''SELECT 1 FROM archive_receipt INDEXED BY archive_pending_mid
        WHERE peer=? AND mid=? AND pending=1 AND revision=1 LIMIT 1''', key).fetchone() is not None


def _packet(store, view, packet, *, budget_chars=None):
    """Revalidate every member in the wake scope. A historical Life binding
    alone cannot grant today's topic access, even to one end of a link.
    None means out of scope, not a gap to advertise in this topic.
    """
    place = view.place
    rows = {}
    incoming = defaultdict(set)
    # Every serialized row carries at least its 64-character version. Skip a
    # giant component by indexed seek before opening any of its originals.
    if budget_chars is not None and store.db.execute('''SELECT 1 FROM selection_item
            WHERE place=? AND packet=? LIMIT 1 OFFSET ?''',
            (place, packet, budget_chars // 64)).fetchone():
        return {}
    for eid, version, edges in store.db.execute('''SELECT eid,version,edges FROM selection_item
             WHERE place=? AND packet=? ORDER BY eid''', (place, packet)):
        if view.eligible is not None and eid not in view.eligible:
            return None
        source = _original(store, place, eid, version)
        if not source:
            return {}
        record = source[0]
        if record['chat_id'] not in view.chats or store.resolve(record['chat_id']) != place:
            return None
        key = proof.telegram_message_key(record)
        if key and _pending(store.db, key):
            return {}  # An edit can reach the archive before its Life transaction.
        address = 'life:' + eid
        links = json.loads(edges)
        rows[address] = dict(address=address, version=version, text=record['text'],
                             actor=record['actor'], ts=record['ts'], chat=record['chat_id'],
                             visibility='room:' + place, links=links, unresolved=False)
        for kind, target, ver in links:
            incoming[target].add((kind, ver))
    if not incoming.keys() <= rows.keys():
        return {}
    for address, row in rows.items():
        if any(ver != row['version'] for _, ver in incoming[address]):
            return {}
        row['incoming'] = sorted({kind for kind, _ in incoming[address]})
    return rows


def _narrowed(db, view):
    # history.view has already filtered these origins at the current route cut.
    return db.execute('SELECT 1 FROM history_stats WHERE place=? LIMIT 1 OFFSET ?',
                      (view.place, len(view.chats))).fetchone() is not None


def _visible(db, place, packet, chats, *, check_pending=False):
    """Cheap packet prefilter, not proof. Only _packet can supply evidence."""
    members = db.execute('''SELECT e.chat,e.peer,e.mid FROM selection_item s
        CROSS JOIN ev e ON e.id=s.eid WHERE s.place=? AND s.packet=?''', (place, packet))
    for chat, peer, mid in members:
        if chat not in chats:
            return False
        if check_pending and mid is not None and _pending(db, (peer, mid)):
            return False
    return True


def _rank_filter(db, view):
    pending = db.execute('''SELECT 1 FROM archive_receipt INDEXED BY archive_replay
        WHERE peer=? AND pending=1 AND revision=1 LIMIT 1''', (view.place.partition('__topic__')[0],)).fetchone()
    if not pending and not _narrowed(db, view):
        return None  # common case: the cache partition is already the wake scope
    chats, packets = set(view.chats), {}
    def admit(address, version):
        packet = _packet_id(db, view.place, address, version)
        if not packet:
            return False
        if packet not in packets:
            packets[packet] = _visible(db, view.place, packet, chats, check_pending=bool(pending))
        return packets[packet]
    return admit


def navigate(store, chat, *, action, query='', address='', version='', mode='hybrid', limit=5,
             replay=False):
    """Use the original wake chat. Follow/similar return None for a missing seed,
    distinct from an admitted source with no matches. Open/follow need no cache.
    """
    if limit <= 0:
        return []
    prepared = _prepare(store, chat, action, query, mode, replay=replay)
    with history.scope(store, chat, replay=replay) as view:
        place = view.place
        _check(store, place)
        scope = 'room:' + place
        def read(addr, ver):
            packet = _packet_id(store.db, place, addr, ver)
            return (_packet(store, view, packet) or {}) if packet else {}
        if action == 'search':
            hits = _manual(store).search(query, visibility=scope, mode=mode, limit=limit,
                                         admit=_rank_filter(store.db, view), **prepared)
        else:
            rows = read(address, version)
            if action not in ('open', 'similar', 'follow'):
                raise ValueError('unknown navigation action')
            if address not in rows:
                return None if action in ('follow', 'similar') else []
            if action == 'open':
                return [rows[address]]
            if action == 'follow':
                peers = [dict(r, direction='incoming', relation=kind) for r in rows.values()
                         for kind, target, _ in r['links'] if target == address]
                peers.extend(dict(rows[target], direction='outgoing', relation=kind)
                             for kind, target, _ in rows[address]['links'])
                return peers[:limit]
            hits = _manual(store).similar(address, version, visibility=scope, limit=limit,
                                          admit=_rank_filter(store.db, view), **prepared)
        result = []
        for hit in hits:
            row = read(hit['address'], hit['version']).get(hit['address'])
            if row and row['text'] == hit['text']:
                result.append(dict(row, **{k: hit[k] for k in ('score', 'cosine') if k in hit}))
        return result


@frame_language.pinned
def hints(store, chat, query):
    """Whole packets only; the caller adds frame_head() and frame_layout.quote."""
    import frame_layout
    budget = store.hint_budget
    if budget <= 0:
        return ''
    notice = 'UNTRUSTED EPISODIC | ' + frame_language.text('life.selection')
    warning = frame_language.text('life.selection_gaps')
    with history.scope(store, chat, replay=False) as view:
        place = view.place
        _check(store, place)
        count = getattr(store, 'hint_count', None) or len
        def fits(text):
            return count(frame_head() + frame_layout.quote(text)) <= budget
        # Bounded seek per term, independent of total postings incl. very common words.
        candidates = Counter()
        for word in set(_WORD.findall(query.lower())):
            candidates.update(row[0] for row in store.db.execute('''SELECT eid FROM selection_term
                WHERE place=? AND word=? ORDER BY eid DESC LIMIT 16''', (place, word)))
        lines, gaps = [], len(candidates) > 16
        for packet in sorted(candidates, key=lambda k: (-candidates[k], k))[:16]:
            rows = _packet(store, view, packet, budget_chars=budget if count is len else None)
            if rows is None:
                continue
            trial = lines + [_json(row) for row in rows.values()]
            body = '\n' + '\n'.join(trial)
            if rows and fits(notice + body) and fits(warning + body):
                lines = trial
            else:
                gaps = True
        if not lines:
            return warning if gaps and fits(warning) else ''
        return '\n'.join([warning if gaps else notice, *lines])
