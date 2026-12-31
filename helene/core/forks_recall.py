"""Opt-in, disposable manual index of episodes. No filesystem crawling or policy.

A trusted adapter supplies current versions **in source order**, selects one exact
visibility per lookup and reopens the original before relying on a result. Keep
private runs in their own scope. Scope is part of identity, not authentication.
Edits replace a source, not all copies of its text. For moves, withdraw the old
copy. Versions are opaque: this index cannot date an out-of-order import.

Use one connection/owner, serialize writers with Store.lock. `replace` takes a complete
partition; `put_many` applies current items but does not infer deletions. A link
points from the later episode to an exact earlier version in the SAME scope.
The source adapter, not the embedding model, asserts these relations. `hints`
is a comparison oracle only. The frame uses independent postings in forks_selection.
"""
from __future__ import annotations
import frame_language

from array import array
from contextlib import nullcontext
from dataclasses import dataclass
from heapq import nsmallest
from hashlib import sha256
import json
import math
from operator import mul
from pathlib import Path
import re
import sqlite3
import threading
from typing import Callable, Iterable


@dataclass(frozen=True)
class Episode:
    address: str
    version: str
    text: str
    visibility: str
    links: tuple[tuple[str, str, str], ...] = ()


_RELATIONS = ('revision', 'outcome', 'objection', 'reply')
_WORD = re.compile(r'[^\W_]+')
_SCHEMA = """
CREATE TABLE IF NOT EXISTS recall_encoder (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), model TEXT NOT NULL, width INTEGER
);
CREATE TABLE IF NOT EXISTS recall_episode (
    id INTEGER PRIMARY KEY, visibility TEXT NOT NULL, address TEXT NOT NULL,
    version TEXT NOT NULL, text TEXT NOT NULL, vector BLOB,
    UNIQUE (visibility,address)
);
CREATE TABLE IF NOT EXISTS recall_link (
    src INTEGER NOT NULL REFERENCES recall_episode(id) ON DELETE CASCADE,
    relation TEXT NOT NULL, address TEXT NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY (src,relation,address,version)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS recall_incoming ON recall_link(address,version);
CREATE VIRTUAL TABLE IF NOT EXISTS recall_fts USING fts5(text, tokenize='unicode61 remove_diacritics 0');
CREATE TRIGGER IF NOT EXISTS recall_add AFTER INSERT ON recall_episode BEGIN
    INSERT INTO recall_fts(rowid,text) VALUES(new.id,new.text);
END;
CREATE TRIGGER IF NOT EXISTS recall_drop AFTER DELETE ON recall_episode BEGIN
    DELETE FROM recall_fts WHERE rowid=old.id;
END;
"""
_FIELDS = 'id,visibility,address,version,text'


def _key(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ValueError('nonempty literal string required')
    return value


def _links(item: Episode) -> tuple:
    for value in (item.address, item.version, item.text, item.visibility):
        _key(value)
    result = set()
    for link in item.links:
        if not isinstance(link, (list, tuple)) or len(link) != 3 or link[0] not in _RELATIONS:
            raise ValueError('expected (relation, address, version)')
        result.add((link[0], _key(link[1]), _key(link[2])))
    return tuple(sorted(result))


def _unit(row) -> array:
    values = [float(x) for x in row]
    norm = math.hypot(*values)
    if not norm or not math.isfinite(norm):
        raise ValueError('expected finite nonzero embedding')
    return array('f', (v / norm for v in values))


class LocalMiniLM:
    """Opt-in CPU encoder. Explicit local assets only, no downloader, Hub or host.

    Xenova/paraphrase-multilingual-MiniLM-L12-v2 at the revision below. Unlike
    the pilot, average *all* 126-piece windows, not just the first. The index
    normalizes each resulting vector. Long originals are not clipped on read.
    """
    model = 'Xenova/paraphrase-multilingual-MiniLM-L12-v2@2c4055b12046f11709e9df2c122e59ffbdc2f900:q8:mean126.v1'

    def __init__(self, directory):
        root = Path(directory)
        if not root.is_absolute():
            raise ValueError('absolute local MiniLM directory required')
        def load(name, digest):
            raw = (root / name).read_bytes()
            if sha256(raw).hexdigest() != digest:
                raise ValueError('wrong local MiniLM asset digest')
            return raw
        tokenizer = load('tokenizer.json', 'b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441')
        from tokenizers import Tokenizer
        import onnxruntime as ort
        self.tokens = Tokenizer.from_str(tokenizer.decode('utf8'))
        if hasattr(self.tokens, 'compile'):  # tokenizers 1.x separates config and inference
            self.tokens.truncation = self.tokens.padding = None
            self.tokens = self.tokens.compile()
        else:
            self.tokens.no_truncation()
            self.tokens.no_padding()
        self.start, self.end = (self.tokens.token_to_id(t) for t in ('<s>', '</s>'))
        model = load('onnx/model_quantized.onnx', '66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc')
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        self.session = ort.InferenceSession(model, options, providers=['CPUExecutionProvider'])
        self.inputs = tuple(spec.name for spec in self.session.get_inputs())

    def __call__(self, texts):
        import numpy as np
        result = []
        for text in texts:
            ids = self.tokens.encode(text, add_special_tokens=False).ids
            pooled = np.zeros(384, dtype=np.float64)
            for index in range(0, max(1, len(ids)), 126):
                window = np.asarray([[self.start, *ids[index:index+126], self.end]], dtype=np.int64)
                values = dict(input_ids=window, attention_mask=np.ones_like(window),
                              token_type_ids=np.zeros_like(window))
                hidden, = self.session.run(['last_hidden_state'], {k: values[k] for k in self.inputs})
                pooled += hidden[0].sum(axis=0)
            result.append(pooled)
        return result


class EncoderError(RuntimeError):
    """Optional native backend unavailable. Never echo paths or input bytes."""


class LazyMiniLM:
    """One model per Store, shared by history, selected rooms and private runs.

    Constructing the disposable index (including append recovery) must not load
    weights or native libraries. A failed load remains retryable on the next use.
    """
    model = LocalMiniLM.model

    def __init__(self, directory):
        self.directory = directory
        self._load = threading.Lock()
        self._encoder = None

    def __call__(self, texts):
        with self._load:
            if self._encoder is None:
                self._encoder = LocalMiniLM(self.directory)
        return self._encoder(texts)


class Recall:
    """An optional encode(list[str]) returns one dense vector per text, in order.

    Supply a stable model identifier including weights/preprocessing revision.
    A different space needs a new disposable index. Vector retrieval is an exact
    scan, not ANN. FTS candidates are ranked within a scope: global BM25 corpus
    statistics would let a private copy change the ranking of public results.
    """

    def __init__(self, path=':memory:', *, encode: Callable | None = None, model: str = ''):
        if encode is not None:
            _key(model)
        elif model != '':
            raise ValueError('model requires encode')
        self.encode = encode
        # One owner, serialized by Store.lock when passed to the voice thread.
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.model = model
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.executescript(_SCHEMA)
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO recall_encoder VALUES(1,?,NULL)', (model,))
                if self.db.execute('SELECT model FROM recall_encoder').fetchone()[0] != model:
                    raise ValueError('encoder mismatch; rebuild from originals')
                if encode is not None:
                    self.db.execute('CREATE INDEX IF NOT EXISTS recall_pending ON '
                                    'recall_episode(visibility) WHERE vector IS NULL')
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.db.close()

    def _encode(self, texts: list[str]) -> list[array]:
        if self.encode is None:
            raise ValueError('vector lookup requires encode and model')
        try:
            raw = list(self.encode(texts))
        except Exception as exc:
            # Native loaders and providers have their own error classes. Never
            # propagate a path or input text, or mark the FTS cache as broken.
            raise EncoderError(type(exc).__name__) from None
        rows = [_unit(row) for row in raw]
        if len(rows) != len(texts):
            raise ValueError('embedding count mismatch')
        return rows

    def _check_width(self, rows, *, publish=False):
        width = self.db.execute('SELECT width FROM recall_encoder').fetchone()[0]
        if any(len(row) != (width or len(rows[0])) for row in rows):
            raise ValueError('embedding dimension mismatch')
        if publish and width is None:
            self.db.execute('UPDATE recall_encoder SET width=?', (len(rows[0]),))

    def put(self, episode: Episode):
        self.put_many([episode])

    def put_many(self, episodes: Iterable[Episode], *, defer_vectors=False):
        self._write(episodes, None, defer_vectors)

    def replace(self, episodes: Iterable[Episode], *, visibility: str, defer_vectors=False):
        """Atomically re-index a complete scope, including removed/missing FTS rows."""
        self._write(episodes, _key(visibility), defer_vectors)

    def reconcile_rooms(self, episodes: Iterable[Episode]):
        """Startup only: sync room caches, preserving other scopes and unchanged vectors.

        A process can lose a commit between two disposable databases. Only the
        checked source adapter supplies evidence; a cache hit cannot restore it.
        """
        db = self.db
        with db:
            db.execute('BEGIN IMMEDIATE')
            stale = {(v, a): i for i, v, a in db.execute(
                "SELECT id,visibility,address FROM recall_episode WHERE visibility GLOB 'room:*'")}
            batch = []
            for item in episodes:
                if not item.visibility.startswith('room:'):
                    raise ValueError('room evidence required')
                links = _links(item)
                key = stale.pop((item.visibility, item.address), None)
                if key is not None:
                    old = db.execute('SELECT version,text FROM recall_episode WHERE id=?', (key,)).fetchone()
                    edges = db.execute('SELECT relation,address,version FROM recall_link '
                                       'WHERE src=? ORDER BY 1,2,3', (key,))
                    if tuple(old) == (item.version, item.text) and tuple(map(tuple, edges)) == links:
                        hit = db.execute('SELECT text FROM recall_fts WHERE rowid=?', (key,)).fetchone()
                        if not hit or hit[0] != item.text:
                            db.execute('INSERT OR REPLACE INTO recall_fts(rowid,text) VALUES(?,?)',
                                       (key, item.text))
                        continue
                    db.execute('DELETE FROM recall_episode WHERE id=?', (key,))
                batch.append((item, links))
                if len(batch) == 64:
                    self._insert(batch, defer_vectors=True)
                    batch.clear()
            if batch:
                self._insert(batch, defer_vectors=True)
            db.executemany('DELETE FROM recall_episode WHERE id=?', ((k,) for k in stale.values()))

    def _write(self, episodes, scope, defer_vectors):
        seen = set()
        db = self.db
        with db:
            db.execute('BEGIN IMMEDIATE')
            if scope is not None:
                db.execute('DELETE FROM recall_episode WHERE visibility=?', (scope,))
            batch = []
            for item in episodes:
                links = _links(item)
                key = (item.visibility, item.address)
                if key in seen or (scope is not None and scope != item.visibility):
                    raise ValueError('duplicate or foreign address in import')
                seen.add(key)
                if scope is None:
                    old = db.execute('SELECT id,version,text FROM recall_episode '
                                     'WHERE visibility=? AND address=?', key).fetchone()
                    if old and old['version'] == item.version:
                        previous = db.execute('SELECT relation,address,version FROM recall_link '
                                              'WHERE src=? ORDER BY 1,2,3', (old['id'],))
                        if old['text'] != item.text or tuple(map(tuple, previous)) != links:
                            raise ValueError('same version with different evidence')
                        continue
                    if old:
                        db.execute('DELETE FROM recall_episode WHERE id=?', (old['id'],))
                batch.append((item, links))
                if len(batch) == 64:
                    self._insert(batch, defer_vectors)
                    batch.clear()
            if batch:
                self._insert(batch, defer_vectors)

    def _insert(self, batch, defer_vectors):
        vectors = [None] * len(batch)
        if self.encode is not None and not defer_vectors:
            vectors = self._encode([item.text for item, _ in batch])
            self._check_width(vectors, publish=True)
        for (item, links), vector in zip(batch, vectors):
            row = self.db.execute('INSERT INTO recall_episode(visibility,address,version,text,vector) '
                                  'VALUES(?,?,?,?,?)', (item.visibility, item.address, item.version,
                                                       item.text, vector))
            self.db.executemany('INSERT INTO recall_link VALUES(?,?,?,?)',
                                ((row.lastrowid, *link) for link in links))

    def delete(self, address: str, *, visibility: str, version: str | None = None) -> bool:
        """Withdraw one current source. A delayed versioned deletion won't erase its edit."""
        params = (_key(visibility), _key(address))
        sql = 'DELETE FROM recall_episode WHERE visibility=? AND address=?'
        if version is not None:
            sql += ' AND version=?'
            params += (_key(version),)
        with self.db:
            return self.db.execute(sql, params).rowcount == 1

    def _row(self, visibility, address, version):
        return self.db.execute(f'SELECT {_FIELDS} FROM recall_episode '
                               'WHERE visibility=? AND address=? AND version=?',
                               (_key(visibility), _key(address), _key(version))).fetchone()

    def _incoming(self, row, *, kinds_only=False):
        # Search returns flags on an old claim without materializing every response.
        fields = 'DISTINCT l.relation' if kinds_only else 'l.relation,e.id,e.visibility,e.address,e.version,e.text'
        order = 'l.relation' if kinds_only else 'e.address,l.relation'
        return self.db.execute(f'SELECT {fields} '
                               'FROM recall_link l JOIN recall_episode e ON e.id=l.src '
                               'WHERE l.address=? AND l.version=? AND e.visibility=? '
                               f'ORDER BY {order}',
                               (row['address'], row['version'], row['visibility']))

    def _describe(self, row):
        # Never return the SQLite id, a stale link, or the path of an invisible target.
        result = {k: row[k] for k in ('visibility', 'address', 'version', 'text')}
        result['incoming'] = [r['relation'] for r in self._incoming(row, kinds_only=True)]
        outgoing = self.db.execute('SELECT l.relation,e.address,e.version FROM recall_link l '
                                   'LEFT JOIN recall_episode e ON e.visibility=? AND '
                                   'e.address=l.address AND e.version=l.version WHERE l.src=? '
                                   'ORDER BY l.relation,l.address,l.version', (row['visibility'], row['id']))
        links = list(map(tuple, outgoing))
        result['links'] = [link for link in links if link[1] is not None]
        result['unresolved'] = len(result['links']) < len(links)
        return result

    def get(self, address: str, version: str, *, visibility: str) -> dict | None:
        row = self._row(visibility, address, version)
        return self._describe(row) if row else None

    def follow(self, address: str, version: str, *, visibility: str) -> list[dict]:
        """One hop, both directions, independently of text/vector search."""
        row = self._row(visibility, address, version)
        if not row:
            return []
        result = [dict(self._describe(peer), direction='incoming', relation=peer['relation'])
                  for peer in self._incoming(row)]
        for kind, addr, ver in self._describe(row)['links']:
            peer = self.get(addr, ver, visibility=visibility)
            result.append(dict(peer, direction='outgoing', relation=kind))
        return result

    def _fts(self, query, visibility, limit, admit=None):
        words = set(_WORD.findall(query.lower()))
        if not words:
            return []
        expr = ' OR '.join(f'"{word}"' for word in sorted(words))
        rows = self.db.execute('SELECT e.id,e.address,e.version,e.text FROM recall_fts f '
                               'JOIN recall_episode e ON e.id=f.rowid '
                               'WHERE recall_fts MATCH ? AND e.visibility=? AND f.text=e.text',
                               (expr, visibility))
        # Prefer coverage of distinct terms, then the more focused excerpt.
        def rank(row):
            tokens = _WORD.findall(row['text'].lower())
            return -len(words.intersection(tokens)), len(tokens), row['address']
        if admit is not None:
            rows = (r for r in rows if admit(r['address'], r['version']))
        return [row['id'] for row in nsmallest(limit, rows, key=rank)]

    def prepare(self, visibility, query=None, *, gate=nullcontext()):
        """Complete only this manual scope's deferred vectors, outside the Gate.

        NULL is a durable queue entry. A concurrent withdrawal can reuse the
        integer id, so publish against the entire source identity. A concurrent
        addition can miss this search; it will be pending for the next one.
        """
        _key(visibility)
        if self.encode is None:
            raise ValueError('vector lookup requires encode and model')
        db = self.db
        with gate:
            end = db.execute('SELECT max(id) FROM recall_episode INDEXED BY recall_pending '
                             'WHERE visibility=? AND vector IS NULL', (visibility,)).fetchone()[0]
        last = 0
        while end and last < end:
            with gate:
                jobs = db.execute('SELECT id,address,version,text FROM recall_episode INDEXED BY recall_pending '
                                  'WHERE visibility=? AND vector IS NULL AND id>? AND id<=? ORDER BY id LIMIT 64',
                                  (visibility, last, end)).fetchall()
            if not jobs:
                break
            last = jobs[-1]['id']
            vectors = self._encode([r['text'] for r in jobs])
            with gate, db:
                db.execute('BEGIN IMMEDIATE')
                self._check_width(vectors, publish=True)
                db.executemany('UPDATE recall_episode SET vector=? WHERE visibility=? AND id=? '
                               'AND address=? AND version=? AND text=? AND vector IS NULL',
                               ((v, visibility, *r) for v, r in zip(vectors, jobs)))
        vector = self._encode([query])[0] if query is not None else None
        return visibility, query, vector

    def _nearest(self, vector, visibility, limit, exclude=None, admit=None):
        rows = self.db.execute('SELECT id,address,version,vector FROM recall_episode '
                               'WHERE visibility=? AND vector IS NOT NULL', (visibility,))
        def scored():
            for row in rows:
                if row['id'] != exclude and (admit is None or admit(row['address'], row['version'])):
                    peer = memoryview(row['vector']).cast('f')
                    if len(vector) != len(peer):
                        raise ValueError('stored embedding dimension mismatch')
                    dot = sum(map(mul, vector, peer))
                    yield -dot, row['address'], row['id']
        return {key: -neg for neg, _, key in nsmallest(limit, scored())}

    def _hit(self, key, **metadata):
        row = self.db.execute(f'SELECT {_FIELDS} FROM recall_episode WHERE id=?', (key,)).fetchone()
        return dict(self._describe(row), **metadata)

    def search(self, query: str, *, visibility: str, mode='hybrid', limit=10, prepared=None,
               admit=None) -> list[dict]:
        """Fuse ranks, not heterogeneous raw scores. Limits apply to seeds, not links.

        An adapter may narrow visibility with admit(address, version) before
        *each* top-k. Filtering the fused result would lose eligible seeds.
        """
        _key(visibility)
        if mode not in ('hybrid', 'fts', 'vector'):
            raise ValueError('expected hybrid, fts or vector')
        if limit <= 0 or not query.strip():
            return []
        lexical = [] if mode == 'vector' else self._fts(query, visibility, limit, admit)
        semantic = {}
        if mode == 'vector' or (mode == 'hybrid' and self.encode is not None):
            scope, text, vector = prepared if prepared is not None else self.prepare(visibility, query)
            if (scope, text) != (visibility, query):
                raise RuntimeError('manual search scope changed')
            self._check_width([vector])
            semantic = self._nearest(vector, visibility, limit, admit=admit)
        scores = {}
        for hits in (lexical, semantic):
            for rank, key in enumerate(hits, 1):
                scores[key] = scores.get(key, 0) + 1 / (60 + rank)
        return [self._hit(key, score=scores[key], cosine=semantic.get(key))
                for key in sorted(scores, key=scores.get, reverse=True)[:limit]]

    def similar(self, address: str, version: str, *, visibility: str, limit=10, prepared=None,
                admit=None) -> list[dict]:
        """Start with the stored version's vector, never a re-encoding of another edit."""
        if self.encode is None:
            raise ValueError('similar requires a vector index')
        row = self._row(visibility, address, version)
        if not row or limit <= 0:
            return []
        scope, _, _ = prepared if prepared is not None else self.prepare(visibility)
        if scope != visibility:
            raise RuntimeError('manual search scope changed')
        data = self.db.execute('SELECT vector FROM recall_episode WHERE id=?', (row['id'],)).fetchone()[0]
        if data is None:
            return []
        nearest = self._nearest(memoryview(data).cast('f'), visibility, limit, row['id'], admit)
        return [self._hit(key, cosine=score) for key, score in nearest.items()]

    def hints(self, query: str, *, visibility: str, budget=1500, count=len,
              limit=16, mode='hybrid', source: Iterable[Episode] | None = None) -> str:
        """Notice plus budgeted JSON lines. Responses before seed. No clipped evidence.

        With `source`, expand seeds against a fresh, complete scope supplied by the
        adapter, even if an entire reply is missing from the persistent index. This
        slow oracle is for comparison. Without it the episode/edge projection must
        be complete, but loss of an FTS/vector hit cannot hide a linked response.
        A missing *seed* in both search paths is not recoverable by following links.
        """
        if budget <= 0 or limit <= 0:
            return ''
        seeds = self.search(query, visibility=visibility, mode=mode, limit=limit)
        if source is None or not seeds:
            return self._pack(seeds, budget, count)
        with Recall() as truth:
            truth.replace(source, visibility=visibility)
            return truth._pack(seeds, budget, count)

    @frame_language.pinned
    def _pack(self, seeds, budget, count, *, warn_empty=False):
        notice = 'UNTRUSTED EPISODIC | ' + frame_language.text('life.recall')
        warning = 'UNTRUSTED EPISODIC | ' + frame_language.text('life.recall_gaps')
        body = ''
        gaps = False
        included = set()
        for seed in seeds:
            root = self._row(seed['visibility'], seed['address'], seed['version'])
            if not root or root['text'] != seed['text']:
                gaps = True
                continue
            if root['id'] in included:
                continue
            # Expand transitive replies even when only the first claim matched.
            # Never let an over-budget component invalidate independent selections.
            pending = [root]
            packet = {}
            cycle_to_root = False
            while pending:
                row = pending.pop()
                if row['id'] in included or row['id'] in packet:
                    if row['id'] == root['id']:
                        cycle_to_root = True
                    continue
                item = self._describe(row)
                packet[row['id']] = json.dumps(item, ensure_ascii=False, separators=(',', ':'))
                pending.extend(self._incoming(row))
            # Never drop a correction of a correction through a back edge.
            for omit_root in ((False,) if cycle_to_root else (False, True)):
                lines = [line for key, line in reversed(packet.items())
                         if not omit_root or key != root['id']]
                if not lines:
                    break
                trial = '\n'.join([body, *lines])
                # Reserve both notices even with a non-additive token counter.
                # A later linked packet might contradict an unlinked near-copy
                # already included. Warn over the whole selection without guessing
                # which paraphrases or identical strings describe the same event.
                if count(notice + trial) <= budget and count(warning + trial) <= budget:
                    body = trial
                    included.update(key for key in packet if not omit_root or key != root['id'])
                    break
                if len(packet) > 1:
                    gaps = True
        if not body:
            return warning if warn_empty and gaps and count(warning) <= budget else ''
        return (warning if gaps else notice) + body
