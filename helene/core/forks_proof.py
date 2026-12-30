"""Point proofs for formation and claim consumers. All tables are disposable.

Import has already proved coverage and de-duplicated the DAG. Keep its separate
*automatic* bit: being displayable alone does not make a source evidence. A
revision retires indexed claims and formation candidates by direct reverse edges;
no request, empty queue poll or night pass walks all cursors or historical days.
"""
from __future__ import annotations

import hashlib
import heapq
import json

from core.secrets import credential_floor
import forks_history
import memory_provenance as proof


def init(db):
    for ddl in (
        '''CREATE TABLE IF NOT EXISTS proof_fold(id TEXT PRIMARY KEY, created TEXT,
            automatic INTEGER, visible INTEGER, done INTEGER) WITHOUT ROWID''',
        '''CREATE INDEX IF NOT EXISTS proof_pending ON proof_fold(created,id)
            WHERE automatic=1 AND visible=1 AND done=0''',
        '''CREATE INDEX IF NOT EXISTS proof_excluded ON proof_fold(id)
            WHERE automatic=0 AND visible=1 AND done=0''',
        '''CREATE TABLE IF NOT EXISTS proof_done(id TEXT PRIMARY KEY) WITHOUT ROWID''',
        '''CREATE TABLE IF NOT EXISTS proof_state(id INTEGER PRIMARY KEY, last_run TEXT,
            claims INTEGER DEFAULT 0, patches INTEGER DEFAULT 0, runs INTEGER DEFAULT 0)''',
        '''CREATE TRIGGER IF NOT EXISTS proof_visibility AFTER UPDATE OF presentable,shown_parents ON fold
            BEGIN UPDATE proof_fold SET visible=(new.presentable=1 AND new.shown_parents=0)
                  WHERE id=new.id; END''',
        '''CREATE TRIGGER IF NOT EXISTS proof_consume AFTER INSERT ON proof_done
            BEGIN UPDATE proof_fold SET done=1 WHERE id=new.id; END''',
        '''CREATE TABLE IF NOT EXISTS proof_claim(id TEXT PRIMARY KEY, kind TEXT, subject TEXT,
            salience INTEGER, updated TEXT, visibility TEXT, effective TEXT, digest BLOB,
            day TEXT GENERATED ALWAYS AS (substr(updated,1,10)) VIRTUAL) WITHOUT ROWID''',
        '''CREATE INDEX IF NOT EXISTS proof_person ON proof_claim(subject,salience,updated,id)
            WHERE kind='person' ''',
        '''CREATE INDEX IF NOT EXISTS proof_public ON proof_claim(subject,salience,updated,id)
            WHERE kind='person' AND visibility='public' ''',
        '''CREATE INDEX IF NOT EXISTS proof_self ON proof_claim(day,id) WHERE kind='self' ''',
        '''CREATE TABLE IF NOT EXISTS proof_ref(claim TEXT, source TEXT,
            PRIMARY KEY(claim,source)) WITHOUT ROWID''',
        '''CREATE INDEX IF NOT EXISTS proof_dependents ON proof_ref(source,claim)''',
        '''CREATE TRIGGER IF NOT EXISTS proof_retire_event AFTER UPDATE OF current ON ev
            WHEN old.current=1 AND new.current=0 BEGIN DELETE FROM proof_claim
            WHERE id IN (SELECT claim FROM proof_ref WHERE source=old.id); END''',
        '''CREATE TRIGGER IF NOT EXISTS proof_retire_fold AFTER UPDATE OF presentable ON fold
            WHEN old.presentable=1 AND new.presentable=0 BEGIN DELETE FROM proof_claim
            WHERE id IN (SELECT claim FROM proof_ref WHERE source=old.id); END''',
    ):
        db.execute(ddl)
    db.execute('INSERT OR IGNORE INTO proof_state(id) VALUES(1)')


def eligible_event(event, place=''):
    """An automatic cue must also be safe to quote, before any clipping."""
    if not proof.event_automatic_recall_allowed(event):
        return False
    if event['kind'] == 'conversation_message':
        return forks_history._allowed(event, place)
    return not credential_floor(event['text'], event['actor'], event['source_id'])


def _automatic(db, meta):
    # The canonical graph proof alone allows tombstones and credentials. Bind
    # the additional prompt floor to direct edges, never re-expand ancestors.
    if meta['degraded'] or meta['legacy']:
        return False
    for child in meta['source_compact_ids']:
        row = db.execute('SELECT automatic FROM proof_fold WHERE id=?', (child,)).fetchone()
        if not row or not row[0]:
            return False
    return all(eligible_event(json.loads(body), place) for body, place in db.execute(
        """SELECT e.body,e.place FROM fold_edge x CROSS JOIN ev e ON e.id=x.source
           WHERE x.parent=? AND x.kind='event'""", (meta['id'],)))


def index_fold(db, meta, *, importing=False):
    cid = meta['id']
    automatic = _automatic(db, meta)
    if importing and automatic and not db.execute(
            'SELECT automatic FROM temp.proved_folds WHERE id=?', (cid,)).fetchone()[0]:
        raise RuntimeError('formation contradicts canonical proof')
    db.execute('''INSERT INTO proof_fold SELECT id,?,?,presentable=1 AND shown_parents=0,
                  EXISTS(SELECT 1 FROM proof_done WHERE id=fold.id) FROM fold WHERE id=?''',
               (meta['created_at'], automatic, cid))


def note_run(db, rec):
    """The existing canonical reflection receipt is also the incremental cursor."""
    if rec.get('kind') != 'reflection_run' or rec.get('source') != 'formation':
        return
    meta = rec.get('meta')
    last = meta.get('formation_checkpoint') if isinstance(meta, dict) else None
    if not last:
        return  # old runs used formation.json, not an inferred success marker
    if last['id'] != rec['meta']['run_id'] or last['source_ids'] != rec['refs']:
        raise ValueError('inconsistent formation checkpoint')
    if last['stop_reason'] != 'model_unavailable':
        db.executemany('INSERT OR IGNORE INTO proof_done VALUES(?)', ((x,) for x in rec['refs']))
    db.execute('UPDATE proof_state SET last_run=? WHERE id=1', (json.dumps(last),))


def verify_fold(db, meta):
    """Reopen only: check local invariants at every node of the verified DAG."""
    row = db.execute('''SELECT p.created,p.automatic,p.visible,p.done,
        f.presentable,f.shown_parents, EXISTS(SELECT 1 FROM proof_done WHERE id=f.id),
        (SELECT count(*) FROM fold_edge x CROSS JOIN ev e ON e.id=x.source
         WHERE x.parent=f.id AND x.kind='event' AND e.current=1 AND e.unprovable=0 AND e.place=f.place),
        (SELECT count(*) FROM fold_edge x CROSS JOIN fold c ON c.id=x.source
         WHERE x.parent=f.id AND x.kind='fold' AND c.presentable=1 AND c.place=f.place),
        (SELECT count(*) FROM fold_edge x CROSS JOIN fold a ON a.id=x.parent
         WHERE x.source=f.id AND x.kind='fold' AND a.presentable=1)
        FROM proof_fold p JOIN fold f ON f.id=p.id WHERE p.id=?''', (meta['id'],)).fetchone()
    if not row:
        raise RuntimeError('restored formation proof missing')
    done, events, children, parents = row[6:]
    live = events == len(meta['source_event_ids']) and children == len(meta['source_compact_ids'])
    if tuple(row[:6]) != (meta['created_at'], _automatic(db, meta), live and not parents, done, live, parents):
        raise RuntimeError('restored formation proof mismatch')


def _legacy_state(root):
    try:
        state = json.loads((root / '.state/life/formation.json').read_bytes())
    except FileNotFoundError:
        return {'schema': 1, 'processed_compacts': [], 'last_run': None}
    if (not isinstance(state, dict) or 'hot' in state or not isinstance(state.get('processed_compacts'), list)
            or not all(isinstance(x, str) for x in state['processed_compacts'])):
        raise ValueError('formation cursor requires offline reconciliation')
    return state


def startup(store):
    """Inside the admission transaction. Inventory mutable Markdown only here."""
    db = store.db
    old = _legacy_state(store.root)
    db.executemany('INSERT OR IGNORE INTO proof_done VALUES(?)', ((x,) for x in old['processed_compacts']))
    last = old.get('last_run')
    current = _last(db)
    if last and (not current or last['created_at'] > current['created_at']):
        db.execute('UPDATE proof_state SET last_run=? WHERE id=1', (json.dumps(last),))
    db.execute('DELETE FROM proof_claim')
    db.execute('DELETE FROM proof_ref')
    counts = []
    for folder in ('claims', 'patches', 'reflections'):
        count = 0
        for path in (store.root / 'life' / folder).glob('*.md'):
            count += 1
            if folder == 'claims' and proof._CLAIM_ID_RE.fullmatch(path.stem):
                _index_claim(db, path)
        counts.append(count)
    db.execute('UPDATE proof_state SET claims=?,patches=?,runs=? WHERE id=1', counts)


def _last(db):
    value, = db.execute('SELECT last_run FROM proof_state WHERE id=1').fetchone()
    return json.loads(value) if value else None


def state(store):
    """Explicit whole-cursor export only, never needed for ordinary dispatch."""
    with store.lock:
        store.check()
        return dict(_legacy_state(store.root), last_run=_last(store.db),
                    processed_compacts=[r[0] for r in store.db.execute('SELECT id FROM proof_done ORDER BY id')])


def export_formation(store):
    from core.file_state import replace_text
    snapshot = state(store)
    if snapshot['processed_compacts'] or snapshot['last_run']:
        replace_text(store.root / '.state/life/formation.json', json.dumps(snapshot, ensure_ascii=False, indent=1))


def _digests(db, exclusions=None):
    import formation
    return [item for item in formation._pending_run_digests(set(), exclusions=exclusions) if not db.execute(
        'SELECT 1 FROM proof_done WHERE id=?', (item['id'],)).fetchone()]


def pending(store, limit):
    with store.lock:
        store.check()
        digests = _digests(store.db)
        n = max(0, limit - len(digests)) if limit > 0 else -1
        rows = store.db.execute('''SELECT b.meta FROM proof_fold f INDEXED BY proof_pending
            CROSS JOIN fold_body b ON b.id=f.id WHERE f.automatic=1 AND f.visible=1 AND f.done=0
            ORDER BY f.created DESC,f.id DESC LIMIT ?''', (n,)).fetchall()
        return ([json.loads(r[0]) for r in reversed(rows)] + digests)[-limit:]


def status(store):
    with store.lock:
        store.check()
        # Match the panel's existing 10k ceiling without opening a single compact body.
        db = store.db
        n, = db.execute('''SELECT count(*) FROM (SELECT 1 FROM proof_fold INDEXED BY proof_pending
            WHERE automatic=1 AND visible=1 AND done=0 LIMIT 10000)''').fetchone()
        counts = db.execute('SELECT claims,patches,runs FROM proof_state WHERE id=1').fetchone()
        excluded, = db.execute('''SELECT count(*) FROM (SELECT 1 FROM proof_fold INDEXED BY proof_excluded
            WHERE automatic=0 AND visible=1 AND done=0 LIMIT 10000)''').fetchone()
        exclusions = dict(folds=excluded, digests=0)
        pending = min(10000, n + len(_digests(db, exclusions)))
        return dict(counts, pending=pending, last_run=_last(db), excluded=exclusions)


def written(store, folder, path, created):
    """Refresh the one changed receipt, never scan the containing directory."""
    column = {'claims': 'claims', 'patches': 'patches', 'reflections': 'runs'}[folder]
    with store.transaction():
        store.check()
        if path.parent.resolve() != store.root / 'life' / folder:
            raise RuntimeError('formation path outside active Store')
        db = store.db
        db.execute("UPDATE control SET status='loading'")
        if created:
            db.execute(f'UPDATE proof_state SET {column}={column}+1 WHERE id=1')
        if folder == 'claims':
            _index_claim(db, path)
        store._ready()


def _peer(store, chat):
    import forks_night
    forks_night.check_peer(store, str(chat).partition('__topic__')[0])


def require_sources(store, metas):
    """Called under Gate before reading and again after asynchronous model work."""
    store.check()
    digests = None
    for meta in metas:
        if meta.get('kind') == 'run_digest':
            # runs_nightly atomically replaces its bounded frontier. A task id
            # alone cannot bind the receipt that an earlier phase actually saw.
            if digests is None:
                digests = _digests(store.db)
            if meta not in digests:
                raise RuntimeError('formation digest superseded; select current sources again')
            continue
        row = store.db.execute('''SELECT f.place FROM proof_fold p JOIN fold f ON f.id=p.id
            WHERE p.id=? AND p.automatic=1 AND f.presentable=1''', (meta['id'],)).fetchone()
        if not row:
            raise RuntimeError('formation evidence superseded; select current sources again')
        _peer(store, row[0])


def _leaf_ids(db, cid):
    # Same DFS order as compact_evidence. Stop as soon as the harvest budget
    # fills, instead of expanding every ancestor of a long rolling fold.
    stack = [cid]
    while stack:
        body, = db.execute('SELECT meta FROM fold_body WHERE id=?', (stack.pop(),)).fetchone()
        meta = json.loads(body)
        yield from meta['source_event_ids']
        stack.extend(reversed(meta['source_compact_ids']))


def source_events(store, cid):
    """Caller holds the Gate for iteration. Reject an invalidated cut before yielding any leaf."""
    require_sources(store, [{'id': cid}])
    for eid in _leaf_ids(store.db, cid):
        row = store.db.execute('''SELECT l.day,l.offset,l.size,l.digest,e.place FROM locator l JOIN ev e USING(id)
            WHERE e.id=? AND e.current=1 AND e.unprovable=0''', (eid,)).fetchone()
        if not row:
            raise RuntimeError('formation event no longer current')
        day, offset, size, digest, place = row
        with (store.root / 'life/events' / day).open('rb') as source:
            source.seek(offset)
            raw = source.read(size)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError('formation evidence changed')
        event = json.loads(raw)
        if (event['id'] != eid or not proof.event_row_indexable(event)
                or not eligible_event(event, place)):
            raise RuntimeError('unproved formation event')
        yield event


def _evidence(db, refs):
    """Only at claim admission. Reuse the canonical resolver and its overlap
    check. For a fold, memoize its already-proved answer with the true leaf IDs;
    repeated profile reads need only the direct dependency retirement triggers.
    """
    events, memo = {}, {}
    for ref in refs:
        if proof._COMPACT_ID_RE.fullmatch(ref):
            row = db.execute('''SELECT p.automatic FROM proof_fold p JOIN fold f ON f.id=p.id
                WHERE p.id=? AND f.presentable=1''', (ref,)).fetchone()
            if row and row[0]:
                # Imported folds contain only conversation messages; an
                # automatic Telegram message is a cue, never a direct receipt.
                memo[ref, True] = dict(valid=True, automatic=True, direct=False,
                                       leaves=list(_leaf_ids(db, ref)))
        else:
            row = db.execute('''SELECT body,place FROM ev WHERE id=? AND unprovable=0
                                AND (place IS NULL OR current=1)''', (ref,)).fetchone()
            if row:
                event = json.loads(row[0])
                if proof.event_row_indexable(event) and event['id'] == ref and eligible_event(event, row[1]):
                    events[ref] = event
    return {'events': events, 'current_event_ids': set(events), proof._RESOLUTION_MEMO_KEY: memo}


def _index_claim(db, path):
    import people
    # A contradiction adds a link without changing the original evidence.
    # Even a mixed set referencing a million-leaf fold need not be expanded
    # again: a prior eligible result has survived all retirement triggers.
    old = db.execute('SELECT 1 FROM proof_claim WHERE id=?', (path.stem,)).fetchone()
    old_refs = ([r[0] for r in db.execute('SELECT source FROM proof_ref WHERE claim=? ORDER BY source',
                                         (path.stem,))] if old else None)
    db.execute('DELETE FROM proof_claim WHERE id=?', (path.stem,))
    db.execute('DELETE FROM proof_ref WHERE claim=?', (path.stem,))
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8_000_000:
        return
    raw = path.read_bytes()
    declared, meta = proof.claim_source(path, evidence_index={})
    if (declared not in proof.AUTOMATIC_CLAIM_KINDS or meta['kind'] not in ('person', 'self')
            or credential_floor(meta['subject'], meta['_statement'])):
        return
    refs = meta['evidence_ids']
    if proof._COMPACT_ID_RE.fullmatch(refs[0]) and (len(refs) == 1 or refs == old_refs):
        # A single proved fold cannot overlap itself. Every fold's direct
        # evidence is conversational, so even 'observed' is an inferred cue.
        if not db.execute('''SELECT 1 FROM proof_fold p JOIN fold f ON f.id=p.id
            WHERE p.id=? AND p.automatic=1 AND f.presentable=1''', (refs[0],)).fetchone():
            return
        effective = proof.CLAIM_SUPPORTED_INFERRED_KIND
    else:
        declared, meta = proof.claim_source(path, evidence_index=_evidence(db, refs))
        if not meta.get('_automatic_eligible') or meta['evidence_ids'] != refs:
            return
        effective = meta['_automatic_kind']
    if raw != path.read_bytes():
        return
    db.execute('INSERT INTO proof_claim VALUES(?,?,?,?,?,?,?,?)',
               (meta['id'], meta['kind'], people._slug(meta['subject']), meta['salience'],
                meta['updated_at'], meta['visibility'], effective, hashlib.sha256(raw).digest()))
    db.executemany('INSERT INTO proof_ref VALUES(?,?)', ((meta['id'], ref) for ref in refs))


def _claims(store, rows):
    for cid, digest, effective in rows:
        path = store.root / 'life/claims' / (cid + '.md')
        try:
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).digest() != digest:
                continue  # edited outside formation: never supply cached claim text
            declared, meta = proof.claim_source(path, evidence_index={})
            if declared not in proof.AUTOMATIC_CLAIM_KINDS or hashlib.sha256(path.read_bytes()).digest() != digest:
                continue
        except FileNotFoundError:
            continue
        for ref in meta['evidence_ids']:
            if proof._COMPACT_ID_RE.fullmatch(ref):
                row = store.db.execute('SELECT place FROM fold WHERE id=? AND presentable=1', (ref,)).fetchone()
            else:
                row = store.db.execute('SELECT place FROM ev WHERE id=? AND (place IS NULL OR current=1)',
                                       (ref,)).fetchone()
            if not row:
                raise RuntimeError('claim lost its active proof')
            _peer(store, row[0])
        yield declared, dict(meta, _automatic_eligible=True, _automatic_kind=effective, _evidence_valid=True)


def _fresh_rows(db, horizon):
    # The legacy choice is filename order, NOT newest first. Seek one ordered
    # stream per recent day. A SQL ORDER BY id over a timestamp interval would
    # first sort every fresh claim, even though the consumer only wants eight.
    day = horizon.strftime('%Y-%m-%d')
    cutoff = horizon.strftime('%Y-%m-%dT%H:%M:%S.%f')[:23] + 'Z'
    streams = []
    while True:
        row = db.execute('''SELECT day FROM proof_claim INDEXED BY proof_self
            WHERE kind='self' AND day>=? ORDER BY day LIMIT 1''', (day,)).fetchone()
        if not row:
            break
        stream = db.execute('''SELECT id,digest,effective FROM proof_claim INDEXED BY proof_self
            WHERE kind='self' AND day=? AND updated>=? ORDER BY id''', (row[0], cutoff))
        streams.append(map(tuple, stream))
        day = row[0] + '!'  # exclusive lower bound for fixed-width YYYY-MM-DD
    return heapq.merge(*streams)


def self_claims(store, horizon, consumed):
    with store.lock:
        store.check()
        rows = (r for r in _fresh_rows(store.db, horizon) if r[0] not in consumed)
        for _, meta in _claims(store, rows):
            yield meta


def person_claim(store, cid, include_private=True):
    """Resolve one dossier marker to its exact current receipt, not a fact copy."""
    with store.lock:
        store.check()
        rows = store.db.execute('''SELECT id,digest,effective FROM proof_claim
            WHERE id=? AND kind='person' AND (? OR visibility='public')''', (cid, include_private))
        return next((meta for _, meta in _claims(store, rows)), None)


def person_claims(store, names, include_private, limit=None):
    with store.lock:
        store.check()
        result = []
        index_name = 'proof_person' if include_private else 'proof_public'
        scope = '' if include_private else "AND visibility='public'"
        for name in names:
            rows = store.db.execute(f'''SELECT id,digest,effective FROM proof_claim INDEXED BY {index_name}
                WHERE kind='person' AND subject=? {scope}
                ORDER BY salience DESC,updated DESC,id DESC''', (name,))
            for index, item in enumerate(_claims(store, rows), 1):
                result.append(item)
                if limit and index >= limit:
                    break
        return result
