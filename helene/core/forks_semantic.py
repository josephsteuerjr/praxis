"""Disposable, opt-in semantic ranking of current Life history (not selections).

history_item owns admission. Queue its *identity*, not a second copy of the
message, in the same transaction. A local encoder can be arbitrarily slow:
copy a batch, let go of the Gate, then publish only surviving versions. Two
workers may duplicate computation but never need claims or crash recovery.
Only an explicit search scans vectors; it yields the Gate between pages even
on rollback-journal SQLite. Reopen all hits, including the seed of a similar
search. Call the public operations without an enclosing Store lock.
"""
from __future__ import annotations

from dataclasses import dataclass
from heapq import nsmallest
import json
import logging
import math
from operator import mul
import os
import threading

from forks_recall import LocalMiniLM, _unit


_LOAD = threading.Lock()
_PAGE = 256


class EncoderError(RuntimeError):
    """Optional native backend unavailable. Never echo paths or input bytes."""


def _native(call, argument):
    try:
        return call(argument)
    except Exception as exc:
        # Native tokenizers/ONNX raise provider-specific exception classes.
        # Do not import either backend just to name those exceptions.
        raise EncoderError(type(exc).__name__) from None


def init(db):
    for ddl in (
        '''TABLE IF NOT EXISTS semantic_space (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), model TEXT NOT NULL, width INTEGER NOT NULL)''',
        '''TABLE IF NOT EXISTS semantic_item (
            seq INTEGER PRIMARY KEY, place TEXT NOT NULL, chat TEXT NOT NULL,
            version TEXT NOT NULL, vector BLOB)''',
        'INDEX IF NOT EXISTS semantic_queue ON semantic_item(seq) WHERE vector IS NULL',
        '''INDEX IF NOT EXISTS semantic_wait ON semantic_item(place,chat,seq)
           WHERE vector IS NULL''',
        '''INDEX IF NOT EXISTS semantic_rank ON semantic_item(place,chat,seq)
           WHERE vector IS NOT NULL''',
        '''TABLE IF NOT EXISTS semantic_count (
            place TEXT, chat TEXT, ready INTEGER NOT NULL, epoch INTEGER NOT NULL,
            PRIMARY KEY(place,chat)) WITHOUT ROWID''',
        '''TRIGGER IF NOT EXISTS semantic_enqueue AFTER INSERT ON history_item BEGIN
            INSERT INTO semantic_item VALUES(new.seq,new.place,new.chat,new.version,NULL);
        END''',
        '''TRIGGER IF NOT EXISTS semantic_retire AFTER DELETE ON history_item BEGIN
            DELETE FROM semantic_item WHERE seq=old.seq;
        END''',
        '''TRIGGER IF NOT EXISTS semantic_progress AFTER UPDATE OF vector ON semantic_item BEGIN
            INSERT INTO semantic_count VALUES(new.place,new.chat,
                (new.vector IS NOT NULL)-(old.vector IS NOT NULL),1)
            ON CONFLICT(place,chat) DO UPDATE SET ready=ready+excluded.ready,epoch=epoch+1;
        END''',
        '''TRIGGER IF NOT EXISTS semantic_drop AFTER DELETE ON semantic_item BEGIN
            UPDATE semantic_count SET ready=ready-1,epoch=epoch+1
                WHERE old.vector IS NOT NULL AND place=old.place AND chat=old.chat;
            INSERT INTO semantic_item SELECT seq,place,chat,version,NULL
                FROM history_item WHERE seq=old.seq;
        END''',
    ):
        db.execute('CREATE ' + ddl)


def restore(db):
    """Startup only. Repair cache holes without re-encoding surviving rows."""
    db.execute('''DELETE FROM semantic_item AS s WHERE NOT EXISTS (
        SELECT 1 FROM history_item h WHERE h.seq=s.seq AND h.place=s.place
        AND h.chat=s.chat AND h.version=s.version)''')
    db.execute('''INSERT INTO semantic_item SELECT seq,place,chat,version,NULL
        FROM history_item h WHERE NOT EXISTS (SELECT 1 FROM semantic_item s WHERE s.seq=h.seq)''')
    db.execute('''UPDATE semantic_item SET vector=NULL WHERE vector IS NOT NULL AND
        length(vector) IS NOT (SELECT 4*width FROM semantic_space)''')
    db.execute('''INSERT INTO semantic_count
        SELECT place,chat,count(*),1 FROM semantic_item INDEXED BY semantic_rank
        WHERE vector IS NOT NULL GROUP BY place,chat
        ON CONFLICT(place,chat) DO UPDATE SET ready=excluded.ready,epoch=epoch+1
        WHERE ready!=excluded.ready''')
    db.execute('''UPDATE semantic_count AS c SET ready=0,epoch=epoch+1
        WHERE ready!=0 AND NOT EXISTS (SELECT 1 FROM semantic_item s INDEXED BY semantic_rank
            WHERE s.place=c.place AND s.chat=c.chat AND s.vector IS NOT NULL)''')


def _available(store):
    cached = getattr(store, '_semantic_encoder', None)
    return cached if cached is not None else getattr(store.recall, 'encode', None)


def configured(store):
    return _available(store) is not None or bool(os.environ.get('PRAXIS_FORKS_MINILM_DIR'))


def encoder(store):
    """Load only on demand, outside the Gate. Share the local model with Recall."""
    with _LOAD:
        model = _available(store)
        if model is None:
            directory = os.environ.get('PRAXIS_FORKS_MINILM_DIR')
            if not directory:
                raise RuntimeError('local semantic encoder not configured')
            model = store._semantic_encoder = _native(LocalMiniLM, directory)
        return model


def _model(store, encode):
    name = getattr(encode, 'model', None)
    if not name and encode is getattr(store.recall, 'encode', None):
        name = getattr(store.recall, 'model', None)
    if not isinstance(name, str) or not name.strip():
        raise ValueError('semantic encoder needs an exact model revision')
    return name


def _space(db):
    row = db.execute('SELECT model,width FROM semantic_space').fetchone()
    return tuple(row) if row else None


def _progress(store, view, encode):
    db = store.db
    ready = epoch = 0
    for origin in view.chats:
        count = db.execute('SELECT ready,epoch FROM semantic_count WHERE place=? AND chat=?',
                           (view.place, origin)).fetchone()
        if count:
            ready += count[0]
            epoch += count[1]
    if view.eligible is not None:
        ready, = db.execute('''SELECT count(*) FROM json_each(?) a CROSS JOIN history_item h
            ON h.eid=a.value CROSS JOIN semantic_item s ON s.seq=h.seq
            WHERE s.vector IS NOT NULL''', (json.dumps(list(view.eligible)),)).fetchone()
    total = view.coverage['indexed']
    space = _space(db)
    if encode is None:
        encode = _available(store)
    configured = encode is not None or bool(os.environ.get('PRAXIS_FORKS_MINILM_DIR'))
    name = _model(store, encode) if encode is not None else LocalMiniLM.model
    if not configured and space:
        name = space[0]
    error = getattr(store, '_semantic_error', '')
    if space and space[0] != name:
        error = 'model_mismatch'
    worker = getattr(store, '_semantic_worker', None)
    result = dict(place=view.place, model=name, configured=configured, total=total, ready=ready,
                  pending=total-ready, partial=ready != total or bool(error),
                  running=worker is not None and worker.is_alive(), error=error,
                  events=view.coverage['events'], current=view.coverage['current'],
                  excluded=view.coverage['excluded'])
    return result, epoch


def status_at(store, view, *, encode=None):
    """Read semantic counters under the caller's history.scope()."""
    return _progress(store, view, encode)[0]


def status(store, chat, *, encode=None):
    """Counts include only eligible current messages of this exact view."""
    import forks_history as history
    with history.scope(store, chat) as view:
        return status_at(store, view, encode=encode)


def _pending(db, batch, view=None, *, newest=True):
    # Fully indexed even for a nearly drained corpus. Alternate new and old
    # ends in the worker so a fresh edit need not wait for the whole import.
    order = 'DESC' if newest else 'ASC'
    if view is None:
        rows = db.execute(f'''SELECT seq FROM semantic_item INDEXED BY semantic_queue
            WHERE vector IS NULL ORDER BY seq {order} LIMIT ?''', (batch,))
        ids = [r[0] for r in rows]
    else:
        ids = []
        for origin in view.chats:
            ids.extend(r[0] for r in db.execute(f'''SELECT seq FROM semantic_item INDEXED BY semantic_wait
                WHERE place=? AND chat=? AND vector IS NULL ORDER BY seq {order} LIMIT ?''',
                                                (view.place, origin, batch-len(ids))))
            if len(ids) == batch:
                break
    result = []
    for seq in ids:
        row = db.execute('''SELECT h.version,e.body FROM semantic_item s
            CROSS JOIN history_item h ON h.seq=s.seq AND h.version=s.version
            AND h.place=s.place AND h.chat=s.chat CROSS JOIN ev e ON e.id=h.eid
            AND e.current=1 AND e.place=h.place AND e.chat=h.chat WHERE s.seq=?''', (seq,)).fetchone()
        if not row:
            raise RuntimeError('semantic queue out of sync; reconcile at startup')
        result.append((seq, row[0], json.loads(row[1])['text']))
    return result


def _vectors(encode, texts):
    vectors = [_unit(row) for row in _native(encode, texts)]
    if len(vectors) != len(texts) or any(len(v) != len(vectors[0]) for v in vectors):
        raise ValueError('semantic encoder count or dimension mismatch')
    return vectors


def _publish(store, jobs, encode, stop=None):
    if not jobs:
        return 0
    if encode is None:
        encode = encoder(store)
    name = _model(store, encode)
    if stop is None:
        vectors = _vectors(encode, [r[2] for r in jobs])
    else:
        # On shutdown wait for at most the active message, not a whole batch.
        vectors = []
        for _, _, text in jobs:
            if stop.is_set():
                return 0
            vectors.extend(_vectors(encode, [text]))
    width = len(vectors[0])
    with store.transaction():
        store.check()
        db = store.db
        db.execute('INSERT OR IGNORE INTO semantic_space VALUES(1,?,?)', (name, width))
        if _space(db) != (name, width) or any(len(v) != width for v in vectors):
            raise ValueError('incompatible semantic encoder; rebuild from originals')
        return db.executemany('''UPDATE semantic_item SET vector=?
            WHERE seq=? AND version=? AND vector IS NULL''',
            ((v, seq, version) for v, (seq, version, _) in zip(vectors, jobs))).rowcount


def drain(store, chat, *, batch=32, encode=None):
    """Run one foreground batch for this chat only; encoding holds no SQL lock."""
    import forks_history as history
    if type(batch) is not int or batch <= 0:
        raise ValueError('expected positive semantic batch size')
    with history.scope(store, chat) as view:
        jobs = _pending(store.db, batch, view)
    published = _publish(store, jobs, encode)
    return dict(status(store, chat, encode=encode), encoded=len(jobs), published=published)


def start(store):
    """Runner only. No downloads. The Store owns and joins this optional thread."""
    if not configured(store):
        return
    if getattr(store, '_semantic_worker', None) is not None:
        return
    stop = threading.Event()

    def work():
        newest = True
        while not stop.is_set():
            try:
                with store.lock:
                    store.check()
                    jobs = _pending(store.db, 8, newest=newest)
                newest = not newest
                _publish(store, jobs, None, stop)
                store._semantic_error = ''
                if not jobs:
                    stop.wait(0.5)
            except Exception as exc:
                # The optional native backend has its own error classes. A
                # failed batch remains pending; never log model inputs or paths.
                reason = str(exc) if isinstance(exc, EncoderError) else type(exc).__name__
                if getattr(store, '_semantic_error', '') != reason:
                    logging.getLogger('praxis-life').warning('Semantic batch failed (%s); retrying', reason)
                store._semantic_error = reason
                stop.wait(10)

    worker = threading.Thread(target=work, name='life-semantic', daemon=True)
    worker.start()
    store._semantic_worker = worker
    store._stack.callback(worker.join)
    store._stack.callback(stop.set)


def _scores(rows, query):
    if any(len(r[2]) != 4 * len(query) for r in rows):
        raise ValueError('semantic cache dimension mismatch')
    try:
        import numpy as np
    except ImportError:  # Also support small injected CPU encoders without NumPy.
        return [sum(map(mul, query, memoryview(r[2]).cast('f'))) for r in rows]
    matrix = np.frombuffer(b''.join(r[2] for r in rows), dtype=np.float32).reshape(len(rows), -1)
    return np.einsum('ij,j->i', matrix, np.asarray(query), dtype=np.float64).tolist()


def _rank(store, view, query, exclude):
    db = store.db
    with store.lock:
        # Bound the walk under concurrent appends. seq is never reused.
        end = db.execute('SELECT max(seq) FROM semantic_item').fetchone()[0] or 0
    for origin in view.chats:
        last = 0
        while last < end:
            with store.lock:
                rows = db.execute('''SELECT s.seq,s.version,s.vector,h.eid FROM semantic_item s
                    INDEXED BY semantic_rank CROSS JOIN history_item h ON h.seq=s.seq
                    WHERE s.place=? AND s.chat=? AND s.vector IS NOT NULL AND s.seq>? AND s.seq<=?
                    AND h.version=s.version AND h.place=s.place AND h.chat=s.chat
                    ORDER BY s.seq LIMIT ?''',
                    (view.place, origin, last, end, _PAGE)).fetchall()
            if not rows:
                break
            for row, score in zip(rows, _scores(rows, query)):
                if view.eligible is not None and row[3] not in view.eligible:
                    continue
                if not math.isfinite(score):
                    raise ValueError('invalid stored embedding')
                address = 'life:' + row[3]
                if address != exclude:
                    yield -score, address, row[1]
            last = rows[-1][0]


def _seed(store, view, address, version):
    import forks_history as history
    hit = history.open_source(store, view, address, version)
    if not hit:
        return None
    row = store.db.execute('''SELECT s.vector FROM history_item h JOIN semantic_item s ON h.seq=s.seq
        WHERE h.eid=? AND s.place=? AND s.chat=? AND s.version=? AND s.vector IS NOT NULL''',
        (address[5:], view.place, hit['chat'], version)).fetchone()
    return memoryview(row[0]).cast('f') if row else None


@dataclass(frozen=True)
class _Ranking:
    view: object
    epoch: int
    encode: object
    seed: tuple
    hits: list | None


def prepare(store, chat, *, query='', address='', version='', limit=10, encode=None):
    """Rank identities without a long-held scope. Not yet safe to display."""
    import forks_history as history
    if (type(limit) is not int or limit <= 0 or bool(address) != bool(version)
            or bool(query.strip()) == bool(address)):
        raise ValueError('expected a query or exact semantic seed, and positive limit')
    if encode is None:
        encode = encoder(store)
    name = _model(store, encode)
    vector = None if address else _vectors(encode, [query])[0]
    with history.scope(store, chat) as view:
        info, start_epoch = _progress(store, view, encode)
        space = _space(store.db)
        if space and name != space[0]:
            raise ValueError('semantic model mismatch')
        seed = (address, version) if address else ()
        if seed:
            vector = _seed(store, view, *seed)
            if vector is None:
                return _Ranking(view, start_epoch, encode, seed, None)
        if space and len(vector) != space[1]:
            raise ValueError('semantic width mismatch')
    hits = nsmallest(limit, _rank(store, view, vector, address)) if info['ready'] else []
    return _Ranking(view, start_epoch, encode, seed, hits)


def finish(store, current, ranking):
    """Publish verified hits and counts at the caller's single final history.scope()."""
    now, epoch = _progress(store, current, ranking.encode)
    view = ranking.view
    if current.place != view.place or current.chat != view.chat or current.chats != view.chats:
        return dict(now, rows=[], gaps=True, partial=True, error='scope_changed_retry')
    if ranking.hits is None or (ranking.seed and _seed(store, current, *ranking.seed) is None):
        return dict(now, rows=[], gaps=True, partial=True, seed_unavailable=True)
    import forks_history as history
    rows = []
    for neg, addr, ver in ranking.hits:
        hit = history.open_source(store, current, addr, ver)
        if hit:
            rows.append(dict(hit, cosine=-neg))
    gaps = (now['partial'] or current != view or epoch != ranking.epoch
            or len(rows) < len(ranking.hits))
    return dict(now, rows=rows, gaps=gaps, partial=gaps)


def search(store, chat, *, query='', address='', version='', limit=10, encode=None):
    """Top-k cosine neighbors or text search. Concurrent changes are disclosed."""
    import forks_history as history
    ranking = prepare(store, chat, query=query, address=address, version=version,
                      limit=limit, encode=encode)
    with history.scope(store, chat) as current:
        return finish(store, current, ranking)
