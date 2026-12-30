"""Disposable, incremental projection of Life's two compact graphs.

The importer owns the transaction and the proof: insert exactly the coverage
output of memory_life._both_graphs, children before parents. Ordinary revisions
can only retire presentation; coverage is immutable. A new compact extends the
coverage digest by one radix path. Never replay the other compacts to render a
short summary or to publish another compact.
"""
from __future__ import annotations
import frame_language

import codecs
import hashlib
import json
from os.path import commonprefix

import memory_life as life


def init(db):
    # No executescript: never commit an importer's in-flight transaction.
    for ddl in (
        # Bootstrap summaries have no source edges. Archive them without ever
        # conferring coverage or putting them on the current frontier.
        'CREATE TABLE IF NOT EXISTS fold_legacy(id TEXT PRIMARY KEY,place TEXT,meta TEXT,recap TEXT)',
        'CREATE INDEX IF NOT EXISTS fold_legacy_place ON fold_legacy(place,id)',
        # Keep the mutable graph separate from the (sometimes huge) recaps.
        """CREATE TABLE IF NOT EXISTS fold(
            id TEXT PRIMARY KEY, place TEXT NOT NULL, presentable INTEGER NOT NULL,
            shown_parents INTEGER NOT NULL DEFAULT 0 CHECK(shown_parents >= 0),
            first_epoch REAL NOT NULL, last_epoch REAL NOT NULL, tier INTEGER NOT NULL,
            event_count INTEGER NOT NULL, block_chars INTEGER NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS fold_place ON fold(place, id)",
        """CREATE INDEX IF NOT EXISTS fold_frontier ON fold(place, first_epoch, id)
           WHERE presentable=1 AND shown_parents=0""",
        """CREATE INDEX IF NOT EXISTS fold_latest ON fold(place, last_epoch, id)
           WHERE presentable=1 AND shown_parents=0""",
        """CREATE INDEX IF NOT EXISTS fold_widest ON fold(place,event_count,tier,first_epoch,id)
           WHERE presentable=1 AND shown_parents=0""",
        # Keep display columns before meta: even a short recap following 500
        # event IDs would otherwise require walking SQLite overflow pages.
        """CREATE TABLE IF NOT EXISTS fold_body(
            id TEXT PRIMARY KEY, display TEXT NOT NULL, recap TEXT NOT NULL,
            meta TEXT NOT NULL, digest TEXT NOT NULL)""",
        # Direct edges only. Ordered source lists remain intact in meta.
        """CREATE TABLE IF NOT EXISTS fold_edge(
            parent TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
            PRIMARY KEY(parent, kind, source)) WITHOUT ROWID""",
        "CREATE INDEX IF NOT EXISTS fold_reverse ON fold_edge(kind, source, parent)",
        """CREATE TABLE IF NOT EXISTS fold_cut(
            place TEXT PRIMARY KEY, members_hash TEXT NOT NULL, root_hash TEXT NOT NULL,
            visible INTEGER NOT NULL DEFAULT 0 CHECK(visible >= 0))""",
        """CREATE TABLE IF NOT EXISTS fold_radix(
            place TEXT NOT NULL, prefix TEXT NOT NULL, children TEXT NOT NULL,
            PRIMARY KEY(place,prefix)) WITHOUT ROWID""",
        """CREATE TABLE IF NOT EXISTS fold_summary(
            place TEXT PRIMARY KEY, budget TEXT NOT NULL, rendered TEXT NOT NULL)""",
    ):
        db.execute(ddl)


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _cut(place, members_hash, root_hash):
    return _hash(['life.coverage.radix.v1', place, members_hash, root_hash])


def _ensure_cut(db, place):
    db.execute('INSERT OR IGNORE INTO fold_cut(place,members_hash,root_hash) VALUES(?,?,?)',
               (place, _hash([place]), _hash({})))


def _update_radix(db, place, cid, meta, recap_hash, *, previous=None):
    """Path-compressed radix tree of SHA256 keys, independent of import order.

    Each branch commits to <=16 pairs of (absolute child prefix, child digest).
    Full 64-nibble prefixes denote leaves; only branches have rows, and only the
    root can have a single child. Insertion splits at most one compressed edge.
    The old linear hash of an ID-ordered JSON array would require rehashing the
    *entire suffix* on an out-of-order publication.
    """
    key = _hash(cid)
    leaf = _hash([cid, meta, recap_hash])
    if previous is None:
        _ensure_cut(db, place)
    root = db.execute('SELECT root_hash FROM fold_cut WHERE place=?', (place,)).fetchone()
    if root is None:
        raise ValueError('missing fold radix root')
    expected = root[0]
    prefix = ''
    path = []
    while True:
        row = db.execute('SELECT children FROM fold_radix WHERE place=? AND prefix=?',
                         (place, prefix)).fetchone()
        children = json.loads(row[0]) if row else {}
        if _hash(children) != expected:
            raise ValueError('inconsistent fold radix path')
        path.append((prefix, children))
        edge = key[:len(prefix) + 1]
        match = next((p for p in children if p.startswith(edge)), None)
        if match == key:
            if previous is None or children[key] != _hash([cid, meta, previous]):
                raise ValueError('unexpected fold radix leaf')
            break
        if previous is not None and (not match or not key.startswith(match)):
            raise ValueError('missing fold radix leaf')
        if match is None:
            break
        expected = children.pop(match)
        if not key.startswith(match):
            path.append((commonprefix((match, key)), {match: expected}))
            break
        prefix = match
    for prefix, children in reversed(path):
        children[key] = leaf
        db.execute('''INSERT INTO fold_radix(place,prefix,children) VALUES(?,?,?)
                      ON CONFLICT(place,prefix) DO UPDATE SET children=excluded.children''',
                   (place, prefix, json.dumps(children, separators=(',', ':'))))
        key, leaf = prefix, _hash(children)
    db.execute('UPDATE fold_cut SET root_hash=? WHERE place=?', (leaf, place))


def reference_boundary(place, members, coverage):
    """Offline cross-check from the original Life graph, not the SQL paths."""
    def branch(leaves, depth):
        groups = {}
        for key, leaf in leaves.items():
            groups.setdefault(key[depth], {})[key] = leaf
        children = {}
        for group in groups.values():
            prefix = commonprefix(list(group))
            children[prefix] = group[prefix] if len(group) == 1 else branch(group, len(prefix))
        return _hash(children)

    leaves = {_hash(cid): _hash([cid, meta, hashlib.sha256(text.encode()).hexdigest()])
              for cid, (meta, text) in coverage.items()}
    return _cut(str(place), _hash(sorted(map(str, members))), branch(leaves, 0))


def put(db, place, meta, text) -> bool:
    """Project one proved coverage node. Return whether it is also presentable."""
    place, cid = str(place), meta['id']
    leaves, children = meta['source_event_ids'], meta['source_compact_ids']
    db.executemany('INSERT INTO fold_edge(parent,kind,source) VALUES(?,?,?)',
                   ((cid, kind, source) for kind, ids in (('event', leaves), ('fold', children))
                    for source in ids))
    # Anchor both probes on this node's direct edges. Without CROSS JOIN an
    # unanalysed database can enumerate the entire place for *each* parent.
    n, current = db.execute("""
        SELECT count(*), min(e.current) FROM fold_edge x CROSS JOIN ev e ON e.id=x.source
        WHERE x.parent=? AND x.kind='event' AND e.place=? AND e.unprovable=0""",
        (cid, place)).fetchone()
    m, visible = db.execute("""
        SELECT count(*), min(c.presentable) FROM fold_edge x CROSS JOIN fold c ON c.id=x.source
        WHERE x.parent=? AND x.kind='fold' AND c.place=?""", (cid, place)).fetchone()
    if n != len(leaves) or m != len(children) or not (n or m):
        raise ValueError('incomplete or foreign compact input: ' + cid)
    shown = (not n or current == 1) and (not m or visible == 1)
    first = life._epoch(meta.get('first_ts')) or life._epoch(meta.get('created_at'))
    last = life._epoch(meta.get('last_ts') or meta.get('created_at'))
    block_chars = len(life._summary_block(meta, '')) + len(text)
    db.execute('''INSERT INTO fold(id,place,presentable,first_epoch,last_epoch,tier,event_count,
                                  block_chars) VALUES(?,?,?,?,?,?,?,?)''',
               (cid, place, shown, first, last, meta['tier'], meta['event_count'], block_chars))
    # No frontier member consumes another frontier member. The existing Life
    # renderer therefore needs no lists of historical sources on a cache miss.
    display = {k: meta[k] for k in ('id', 'tier', 'depth', 'continued', 'degraded', 'event_count')}
    display.update(source_compact_ids=[], first_ts=first)
    digest = hashlib.sha256(text.encode()).hexdigest()
    db.execute('INSERT INTO fold_body(id,meta,digest,display,recap) VALUES(?,?,?,?,?)',
               (cid, json.dumps(meta, ensure_ascii=False), digest,
                json.dumps(display, ensure_ascii=False), text))
    _update_radix(db, place, cid, meta, digest)
    if leaves:
        db.execute("""UPDATE ev SET covered=1 WHERE id IN
                      (SELECT source FROM fold_edge WHERE parent=? AND kind='event')""", (cid,))
    if shown:
        hidden = _adjust_parents(db, cid, 1) if children else 0
        _changed(db, place, 1 - hidden)
    return shown


def rewrite(db, place, meta, recap):
    """Replace an authored recap, never its header, sources or proof status.

    A hidden child may reappear after an edit to a sibling. Keep its size and
    body current too, without rewriting or retiring anyone else's recap.
    """
    place, cid = str(place), meta['id']
    old = db.execute('''SELECT b.digest,b.meta FROM fold f JOIN fold_body b ON b.id=f.id
                        WHERE f.id=? AND f.place=?''', (cid, place)).fetchone()
    if not old or not recap.strip() or _hash(json.loads(old[1])) != _hash(meta):
        raise ValueError('invalid compact rewrite: ' + cid)
    digest = hashlib.sha256(recap.encode()).hexdigest()
    _update_radix(db, place, cid, meta, digest, previous=old[0])
    db.execute('UPDATE fold_body SET recap=?,digest=? WHERE id=?', (recap, digest, cid))
    db.execute('UPDATE fold SET block_chars=? WHERE id=?',
               (len(life._summary_block(meta, '')) + len(recap), cid))
    db.execute('DELETE FROM fold_summary WHERE place=?', (place,))


def _changed(db, place, delta):
    # Replacing one child by its parent changes the text even when delta == 0.
    db.execute('UPDATE fold_cut SET visible=visible+? WHERE place=?', (delta, place))
    db.execute('DELETE FROM fold_summary WHERE place=?', (place,))


def _adjust_parents(db, cid, delta):
    rows = db.execute("""UPDATE fold SET shown_parents=shown_parents+? WHERE id IN
                         (SELECT source FROM fold_edge WHERE parent=? AND kind='fold')
                         RETURNING id,presentable,shown_parents""", (delta, cid))
    # 0 -> 1 hides a child; 1 -> 0 restores it unless it is independently stale.
    return sum(1 for _, valid, count in rows if valid and count == max(0, delta))


def invalidate(db, lost_ids):
    """After updating ev.current, retire each affected node at most once.

    Visit only reverse dependencies and their direct children. In particular
    a still-current sibling reappears iff its *last* visible parent retires.
    No traversal of event lists, recaps, or unaffected branches.
    """
    todo = [('event', eid) for eid in lost_ids]
    changed = {}
    while todo:
        # Materialise this adjacency list before mutating its join partner.
        parents = db.execute('''
            SELECT f.id, f.place FROM fold_edge x CROSS JOIN fold f ON f.id=x.parent
            WHERE x.kind=? AND x.source=? AND f.presentable=1''', todo.pop()).fetchall()
        for cid, place in parents:
            count, = db.execute('UPDATE fold SET presentable=0 WHERE id=? RETURNING shown_parents',
                                (cid,)).fetchone()
            restored = _adjust_parents(db, cid, -1)
            changed[place] = changed.get(place, 0) + restored - int(count == 0)
            todo.append(('fold', cid))
    for place, delta in changed.items():
        _changed(db, place, delta)


def _budget(max_chars):
    try:
        return max(0, int(max_chars))
    except (TypeError, ValueError):
        return 7000


_WIDEST = '''SELECT id,block_chars FROM fold INDEXED BY fold_widest
             WHERE place=? AND presentable=1 AND shown_parents=0
             ORDER BY event_count DESC,tier DESC,first_epoch DESC,id DESC LIMIT 1'''
_NEWEST = '''SELECT id,block_chars FROM fold INDEXED BY fold_frontier
             WHERE place=? AND presentable=1 AND shown_parents=0
             ORDER BY first_epoch DESC,id DESC'''


def _read_block(db, cid, remaining):
    rowid, display = db.execute('SELECT rowid,display FROM fold_body WHERE id=?', (cid,)).fetchone()
    # blobopen avoids reading a multi-MB recap (or its provenance) just for the
    # first few lines. Read enough UTF-8 for one character beyond the cut, so
    # the common renderer retains its exact oversized-block warning.
    with db.blobopen('fold_body', 'recap', rowid, readonly=True) as blob:
        size = min(len(blob), 4 * (remaining + 1))
        text = codecs.getincrementaldecoder('utf-8')().decode(blob.read(size), final=size == len(blob))
    return json.loads(display), text


@frame_language.pinned
def summary(db, place, max_chars=7000) -> str:
    """Read-only; even a cold budget seeks two indexes and only fetches kept bodies."""
    place, budget = str(place), _budget(max_chars)
    hit = db.execute('SELECT rendered FROM fold_summary WHERE place=? AND budget=?',
                     (place, f'{budget}:{frame_language.fingerprint()}')).fetchone()
    if hit is not None:
        return hit[0]
    widest = db.execute(_WIDEST, (place,)).fetchone()
    if widest is None:
        return ''
    remaining = budget - len(life._CONTINUITY_WARNING) - 2
    if remaining <= 0:
        return life._CONTINUITY_WARNING[:budget]
    total, = db.execute('SELECT visible FROM fold_cut WHERE place=?', (place,)).fetchone()
    newest = db.execute(_NEWEST, (place,))
    kept = {cid: _read_block(db, cid, remaining)
            for cid in life._summary_keep(widest, newest, remaining)}
    return life.render_context_summary(kept, max_chars=budget, frontier_size=total)


def boundary(db, place, *, shared_room=None) -> str:
    """Versioned coverage identity. Edits affect only presentation, not this cut."""
    place = str(place)
    row = db.execute('SELECT members_hash,root_hash FROM fold_cut WHERE place=?', (place,)).fetchone()
    local = _cut(place, *row) if row else _cut(place, _hash([place]), _hash({}))
    if shared_room is None:
        return local
    return _hash(['life.shared.radix.v1', local, boundary(db, shared_room)])


@frame_language.pinned
def prime(db, place, max_chars=7000, *, members=None):
    """Warm one budget per place; invalidation never walks old budgets."""
    place, budget = str(place), _budget(max_chars)
    _ensure_cut(db, place)
    if members is not None:
        db.execute('UPDATE fold_cut SET members_hash=? WHERE place=?',
                   (_hash(sorted(map(str, members))), place))
    rendered = summary(db, place, budget)
    db.execute('INSERT OR REPLACE INTO fold_summary(place,budget,rendered) VALUES(?,?,?)',
               (place, f'{budget}:{frame_language.fingerprint()}', rendered))
