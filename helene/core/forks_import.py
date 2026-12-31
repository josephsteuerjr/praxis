"""Prove Markdown folds against freshly imported Life. Only read_fold is also hot.

The caller holds the source lease, owns the transaction (including rollback on
any error) and compares the complete source set with its seals before commit.
No read cache or all-history evidence index participates in this proof.
"""
from __future__ import annotations

import json
import os
import sqlite3

import forks_events as events
import forks_folds as graph
import memory_life as life
import memory_provenance as proof


def read_fold(store, path):
    """Parse and seal one authentic v1 file. The caller proves its source graph."""
    if (path.parent.parent != store.root / 'life' / 'compacts' or path.suffix != '.md'
            or path.resolve(strict=True) != path or not path.is_file()):
        raise ValueError('forks: unexpected compact path')
    # Publication accepts at most 2M Unicode characters. Even invalid inputs
    # cannot require reading more than the corresponding maximum UTF-8 size.
    with path.open('rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > 8_000_000:
            raise ValueError('forks: oversized canonical compact: ' + path.name)
        raw = handle.read(size + 1)
        if len(raw) != size:
            raise ValueError('forks: compact changed while reading: ' + path.name)
    text = raw.decode('utf8')
    _, candidates = proof._compact_file_index(path, store.root, text=text)
    meta = candidates.get(path.stem)
    header = life._META_RE.fullmatch(text.partition('\n')[0].strip())
    if not meta or not header or header[1] != 'compact':
        raise ValueError('forks: invalid canonical compact: ' + path.name)
    if meta['legacy'] and (meta['source_event_ids'] or meta['source_compact_ids'] or meta['event_count']):
        raise ValueError('forks: unexpected sources on legacy compact')
    # Keep authored CRLF as the edition reader does. Normalize only for
    # checking the structural provenance footer, never for quoting a recap.
    import re
    recap = life._compact_recap(re.sub(r'\r(?!\n)', '\n', text))
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    origin = ['## Происхождение']
    if meta['source_event_ids']:
        origin.append('- Events: ' + ', '.join(meta['source_event_ids']))
    if meta['source_compact_ids']:
        origin.append('- Compacts: ' + ', '.join(meta['source_compact_ids']))
    # Older Markdown may carry a note after the complete writer-owned
    # provenance section. Never read edges from this prose. Reject conflicting
    # or truncated source lists even if one valid section also exists.
    marker = '\n' + '\n'.join(origin) + '\n'
    _, found, tail = text.partition(marker)
    if (not recap or not found or (tail and (text.count('\n## Происхождение\n') != 1 or
            any(s in '\n'+tail for s in ('\n- Events:', '\n- Compacts:', '<!-- praxis-compact:'))))):
        raise ValueError('forks: missing recap or inconsistent compact links: ' + path.name)
    store.seal(path, raw)
    return meta, recap


class _Sources:
    """Node-local view for the canonical resolver. Keep one event body at a time."""

    def __init__(self, db, place):
        self.db, self.place = db, place
        self.current = set()

    def get(self, eid):
        record = self.db.execute('''SELECT body,current,chat FROM ev
                                    WHERE id=? AND place=? AND unprovable=0''',
                                 (eid, self.place)).fetchone()
        if record is None:
            return None
        # ev.put validated the envelope and globally unique ID at ingestion.
        row = json.loads(record[0])
        if row.get('kind') != 'conversation_message' or row.get('chat_id') != record[2]:
            return None
        if record[1]:
            self.current.add(eid)
        return row


def _prove(store, place, meta):
    """Reuse Life's rules for rolling/tier edges, lineages, counts and bounds.

    Only strictly shallower children have a proof. The resolver sees all
    direct sources; duplicate *transitive* leaves are checked separately below.
    """
    cid = meta['id']
    nodes = {cid: meta}
    for child in meta['source_compact_ids']:
        row = store.db.execute('SELECT * FROM temp.proved_folds WHERE id=?', (child,)).fetchone()
        if row is None:
            raise ValueError('forks: missing or non-descending child: ' + cid)
        nodes[child] = dict(row)
    sources = _Sources(store.db, place)
    evidence = dict(compacts=nodes, events=sources, places=store.bindings)
    leaves = proof._NodeLeaves()
    resolver = proof._resolve_compact_node(cid, evidence, sources.current, False, leaves, set(), [])
    child_summary = None
    while True:
        try:
            child = resolver.send(child_summary)
        except StopIteration as result:
            answer = result.value
            break
        child_summary = nodes[child]
        leaves.inherit(child_summary['event_count'])
    if not answer['valid']:
        raise ValueError('forks: unproved compact sources: ' + cid)
    store.db.execute('INSERT INTO temp.proved_folds VALUES (?,?,?,?,?,?,?,?,?)',
                     (cid, meta['chat_id'], meta['tier'], meta['depth'], meta['event_count'],
                      answer['first_ts'], answer['last_ts'], answer['automatic'], answer['direct']))


def _check_overlap(db):
    # An event may occur in separate histories. It cannot reach any one
    # ancestor by two paths. Such paths must diverge at a shared event/fold
    # and reconverge at two different direct edges of some parent. Propagate
    # only those shared origins, once per ancestor (UNION, not UNION ALL).
    # Pure rolling chains and individual leaves need only one index scan.
    overlap = db.execute('''
        WITH RECURSIVE reach(origin,kind,node) AS (
            SELECT source,kind,source FROM fold_edge INDEXED BY fold_reverse
            GROUP BY kind,source HAVING count(*) > 1
            UNION
            SELECT r.origin,'fold',e.parent FROM reach r CROSS JOIN fold_edge e
            ON e.kind=r.kind AND e.source=r.node
        )
        SELECT e.parent FROM reach r CROSS JOIN fold_edge e
        ON e.kind=r.kind AND e.source=r.node
        GROUP BY r.origin,e.parent HAVING count(*) > 1 LIMIT 1''').fetchone()
    if overlap:
        raise ValueError('forks: repeated transitive event in compact: ' + overlap[0])


def _legacy_archive(store, paths):
    """Offline transition only. Preserve historical files outside BOTH legacy graphs.

    The legacy reader can parse a recap without accepting its provenance.
    A new reader must not promote that interpretation or discard its original.
    Pin the precise bytes used to make that decision; normal publication remains strict.
    """
    evidence, stamp = proof.publication_evidence_index(store.root)
    by_place = {}
    for path in paths:
        header = life.read_artifact_meta(path)
        meta, text = life._read_compact_candidate(path,header['chat_id'])
        if not meta or meta['id'] != path.stem or meta['id'] in evidence['duplicate_compacts']:
            raise ValueError('unreadable historical summary')
        place = store.resolve(meta['chat_id'])
        by_place.setdefault(place,{})[meta['id']] = meta,text
    archive = {}
    for parsed in by_place.values():
        admitted = life._filter_compact_graph(parsed,evidence,presentable=False)
        for cid in parsed.keys() - admitted.keys():
            meta, text = parsed[cid]
            path = life.BASE / meta['path']
            archive[cid] = meta,text,evidence[proof._PUBLICATION_READ_COMPACTS][path.as_posix()]
    if stamp != proof.publication_evidence_stamp(store.root):
        raise RuntimeError('source changed while establishing legacy coverage')
    return archive


def load_folds(store, paths, *, legacy_cut=False, progress=None) -> set[str]:
    """Consume proof._publication_paths' compacts exactly once, in any order.

    Stage the publication proof's own parse in SQLite, not a second file read.
    Temp tables spill to disk on stock SQLite. The caller supplies a fresh
    projection, resolved places and the immutable bindings from this same cut.
    """
    db = store.db
    if not db.in_transaction:
        raise RuntimeError('forks: fold import requires an enclosing transaction')
    import forks_proof
    forks_proof.init(db)
    db.execute('''CREATE TEMP TABLE pending_folds(
                  id TEXT PRIMARY KEY, depth INTEGER NOT NULL, meta TEXT, recap TEXT)''')
    db.execute('CREATE INDEX temp.pending_order ON pending_folds(depth,id)')
    db.execute('''CREATE TEMP TABLE proved_folds(
                  id TEXT PRIMARY KEY, chat_id TEXT, tier INTEGER, depth INTEGER,
                  event_count INTEGER, first_ts TEXT, last_ts TEXT, automatic, direct) WITHOUT ROWID''')
    places = set()
    if legacy_cut:
        paths = list(paths)
    historical = _legacy_archive(store,paths) if legacy_cut and paths else {}
    for i, path in enumerate(paths):
        if progress:
            progress(58 + 7 * i // len(paths), 'folds')
        if path.stem in historical:
            import hashlib
            meta,recap,digest = historical[path.stem]
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest or path.resolve() != path:
                raise RuntimeError('archive-only compact changed')
            store.seal(path,raw)
        else:
            meta, recap = read_fold(store, path)
        try:
            db.execute('INSERT INTO temp.pending_folds VALUES(?,?,?,?)',
                       (meta['id'], meta['depth'], json.dumps(meta, ensure_ascii=False), recap))
        except sqlite3.IntegrityError as exc:
            raise ValueError('forks: duplicate compact id: ' + meta['id']) from exc
    for i, (body, recap) in enumerate(db.execute('SELECT meta,recap FROM temp.pending_folds ORDER BY depth,id')):
        if progress:
            progress(65 + 10 * i // len(paths), 'folds')
        meta = json.loads(body)
        chat = meta['chat_id']
        place = events.check_route(chat, store.resolve(chat))
        if meta['legacy'] or meta['id'] in historical:
            db.execute('INSERT INTO fold_legacy VALUES(?,?,?,?)', (meta['id'], place, body, recap))
            continue
        _prove(store, place, meta)
        # A False result means valid coverage, no longer presentable.
        graph.put(db, place, meta, recap)
        import forks_compact
        forks_compact.index(db, place, meta)
        forks_proof.index_fold(db, meta, importing=True)
        places.add(place)
    _check_overlap(db)
    db.execute('DROP TABLE temp.pending_folds')
    db.execute('DROP TABLE temp.proved_folds')
    return places
