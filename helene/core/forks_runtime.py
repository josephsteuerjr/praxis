"""Durable, disposable Life projection. See ARCHITECTURE for the ownership protocol.

One local filesystem. Participating processes share a lifetime lease. A short
exclusive gate protects each original + SQL operation, including recovery. An
interrupted append has exactly two admissible outcomes: absent, or the exact
bytes of the intent. Never append on the basis of an ambiguous error.
"""
from __future__ import annotations
import frame_language

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from core.file_state import sync_directory
from forks_io import acquire, sync_file

_CURRENT = None
VERSION = 11  # edition: revision namespace includes the Bot API account
PORTABLE_LIFE = 1  # the external epoch, not the former path, identifies the projection


class LinkedButUnconfirmed(RuntimeError):
    """The source exists. Do not retry as if publication failed."""


def active():
    if _CURRENT is None:
        import forks_service
        forks_service.require_writer()
    elif _CURRENT.pid != os.getpid():
        raise RuntimeError('forked child must open a new Store')
    return _CURRENT


@contextlib.contextmanager
def activate(store):
    global _CURRENT
    if _CURRENT is not None:
        raise RuntimeError('one active Store per process')
    with store.lock:
        store.check()
        _CURRENT = store
    try:
        yield store
    finally:
        _CURRENT = None


def unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError('ambiguous JSON')
    return obj


def _sync(path):
    sync_file(path)
    sync_directory(path.parent)


class Gate:
    def __init__(self, file):
        self.local = threading.RLock()
        self.depth = 0
        self.file = file
        self.pid = os.getpid()

    def __enter__(self):
        if self.pid != os.getpid():
            raise RuntimeError('inherited Life connection')
        with contextlib.ExitStack() as rollback:
            rollback.enter_context(self.local)
            if self.depth == 0:
                if os.name == 'nt':
                    self._gate = rollback.enter_context(Path(self.file.name).open('ab'))
                    acquire(self._gate, exclusive=True, wait=True)
                else:
                    acquire(self.file, exclusive=True, wait=True)
            self.depth += 1
            rollback.pop_all()
        return self

    def __exit__(self, *_):
        try:
            self.depth -= 1
            if not self.depth:
                if os.name == 'nt':
                    self._gate.close()
                else:
                    import fcntl
                    fcntl.flock(self.file, fcntl.LOCK_UN)
        finally:
            self.local.release()


@contextlib.contextmanager
def legacy_write(root):
    """Outside service mode, never let a legacy helper bypass an open projection."""
    import forks_service
    with forks_service._lease(Path(root), offline=False):
        forks_service.require_writer()
        with _legacy_writer_lock(root):
            yield


@contextlib.contextmanager
def _legacy_writer_lock(root):
    lease = Path(root) / '.state' / 'forks2.lease'
    if lease.exists():
        # Serialize legacy writers before probing the lifetime lease. A live
        # SQL reader still refuses bypass immediately (no infinite lease wait).
        with lease.with_suffix('.legacy').open('ab') as serial, lease.open('ab') as file:
            acquire(serial, exclusive=True, wait=True)
            acquire(file, exclusive=True)
            import forks_service
            forks_service.require_writer()
            yield
    else:
        yield


def _hash(previous, raw):
    # A line chain, not a final digest recomputed from the entire day on append.
    return hashlib.sha256(previous + raw).digest()


@contextlib.contextmanager
def _memory_subjournal(db):
    """Bulk writes only. Do not change the durable journal or synchronous.

    A single large trigger/statement can spill SQLite's statement journal;
    it then rewrites page before-images to that file for millions of small
    statements. The main pager samples temp_store on BEGIN IMMEDIATE. Restore
    the setting before creating the potentially large fold staging tables.
    Changing temp_store discards TEMP objects; never evict a caller's data.
    """
    previous, = db.execute('PRAGMA temp_store').fetchone()
    if previous == 2 or db.execute('SELECT 1 FROM sqlite_temp_master LIMIT 1').fetchone():
        yield
        return
    db.execute('PRAGMA temp_store=MEMORY')
    try:
        yield
    finally:
        db.execute(f'PRAGMA temp_store={previous}')


class Store:
    def __init__(self, *, recall=None, hint_budget=0, exclusive=False, fast=False):
        import memory_life as ml
        self.root = ml.MEM_DIR.resolve()
        self.path = self.root / '.state' / 'forks2.sqlite3'
        self.pid = os.getpid()
        self.recall = recall
        self.hint_budget = hint_budget
        self._stack = contextlib.ExitStack()
        self._rebuild = False
        self._exclusive = exclusive
        self._fast = fast and not exclusive
        self._verified = None
        self.bindings = {}
        self._resolve = None

    @classmethod
    def rebuild(cls, place, budget=7000, *, legacy_cut=False):
        """Offline only. Preserve old projection and its sidecars as a set."""
        store = cls()
        store._rebuild = True
        with store:
            store.import_room(place, budget, legacy_cut=legacy_cut)

    def __enter__(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            lease = self._stack.enter_context(self.path.with_suffix('.lease').open('ab'))
            acquire(lease, exclusive=self._rebuild or self._exclusive)
            self.lock = Gate(self._stack.enter_context(self.path.with_suffix('.lock').open('ab')))
            with self.lock:
                if self._rebuild:
                    old = self.path.parent / ('forks-retired-' + uuid.uuid4().hex)
                    old.mkdir(mode=0o700)
                    for suffix in ('', '-wal', '-shm', '-journal'):
                        source = self.path.with_name(self.path.name + suffix)
                        if source.exists():
                            source.rename(old / source.name)
                self._open()
                row = self._control()
                if row:
                    import forks_service
                    if forks_service._mode(self.root) == 'active':
                        # Check *before* recovering an append against the local journal.
                        epoch = forks_service._active_epoch(self.root)
                        if epoch.name != 'sql-' + row['incarnation']:
                            raise RuntimeError('interrupted epoch transfer; finish offline before service start')
                    self.incarnation = row['incarnation']
                    if row['status'] == 'append':
                        self._recover(row)
                    self.verify_projection(fast=self._fast)
                    self._startup()
            return self
        except BaseException:
            self._stack.close()
            raise

    def __exit__(self, *_):
        self._stack.close()

    def _receipt(self):
        # Bump the prefix when the verification rules change. DDL (including
        # a removed guard) invalidates the old receipt even on the same v11.
        version, = self.db.execute('PRAGMA schema_version').fetchone()
        return f'checked:1:{version}'

    def verify_projection(self, *, fast=False):
        """One snapshot. Only an ordinary service may reuse a deep verification.

        All originals still have to match, byte for byte. The ready receipt
        covers the SQL projection, carried forward by the same transactions as
        guarded deltas, not by an exit hook (desktop Jobs may end abruptly).
        A missing receipt, including after interrupted append recovery, means
        replaying the expensive per-event, graph and posting checks once.
        """
        import forks_history
        import forks_semantic
        with self.transaction():
            row = self.check()
            receipt = row['intent']
            reuse = fast and self._fast and receipt == self._receipt()
            self._scan(compare_rows=not reuse)
            if not reuse:
                self._check_graph()
                forks_history.verify(self.db)
                self._guards()
                receipt = self._receipt()
                self.db.execute('UPDATE control SET intent=? WHERE id=1', (receipt,))
            # Optional vectors aren't guarded; reconcile holes on every open.
            forks_semantic.restore(self.db)
        self._verified = receipt

    def _open(self):
        import forks_archive as archive
        import forks_events as events
        import forks_folds as folds
        import forks_selection as selection
        db = self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._stack.callback(db.close)
        db.row_factory = sqlite3.Row
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, VERSION):
            raise RuntimeError('different projection format: offline import required')
        existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if existing and not version:
            raise RuntimeError('unversioned partial projection')
        # sqlite.org/wal.html §11. Old distribution builds use rollback journal.
        v = sqlite3.sqlite_version_info
        mode = 'wal' if v >= (3, 51, 3) or v in ((3, 44, 6), (3, 50, 7)) else 'delete'
        if db.execute('PRAGMA journal_mode=' + mode).fetchone()[0] != mode:
            raise RuntimeError('requested safe journal mode not available')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA cache_size=-131072')
        with self.transaction():
            db.execute('CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY CHECK(id=1),root,place,budget,status,intent,incarnation)')
            db.execute('CREATE TABLE IF NOT EXISTS shift(lane TEXT, ts REAL, id TEXT, PRIMARY KEY(lane,ts,id)) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS promotion(kind TEXT, source TEXT, ts TEXT, id TEXT, PRIMARY KEY(kind,source,ts,id)) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS source(path TEXT PRIMARY KEY, size INTEGER, digest BLOB) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS locator(id TEXT PRIMARY KEY,day TEXT,offset INTEGER,size INTEGER,digest TEXT) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS route(chat TEXT PRIMARY KEY,place TEXT) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS revision(place TEXT PRIMARY KEY,generation INTEGER) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS retirement(peer TEXT PRIMARY KEY,generation INTEGER) WITHOUT ROWID')
            db.execute('CREATE TABLE IF NOT EXISTS pressure(place TEXT, tier INTEGER, n INTEGER NOT NULL, PRIMARY KEY(place,tier)) WITHOUT ROWID')
            events.init(db)
            folds.init(db)
            import forks_history
            import forks_semantic
            import forks_inspect
            import forks_night
            import forks_proof
            forks_history.init(db)
            forks_semantic.init(db)
            forks_proof.init(db)
            import forks_compact
            import forks_documents
            forks_compact.init(db)
            forks_inspect.init(db)
            forks_night.init(db)
            forks_documents.init(db)
            db.execute('CREATE INDEX IF NOT EXISTS route_place ON route(place,chat)')
            db.execute('CREATE INDEX IF NOT EXISTS stale_by_place ON fold(place,id) WHERE presentable=0')
            db.execute('''CREATE TRIGGER IF NOT EXISTS pressure_add AFTER INSERT ON fold WHEN new.presentable=1
                       BEGIN INSERT INTO pressure VALUES(new.place,new.tier,1)
                       ON CONFLICT(place,tier) DO UPDATE SET n=n+1; END''')
            db.execute('''CREATE TRIGGER IF NOT EXISTS pressure_change AFTER UPDATE OF presentable,shown_parents ON fold
                       BEGIN UPDATE pressure SET n=n+(new.presentable=1 AND new.shown_parents=0)
                       -(old.presentable=1 AND old.shown_parents=0) WHERE place=new.place AND tier=new.tier; END''')
            archive.init(db)
            selection.init(db)
            if version and any(r[0] not in existing for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")):
                raise RuntimeError('missing projection tables: offline import required')
            db.execute(f'PRAGMA user_version={VERSION}')
        self._stack.callback(selection.close, self)

    def _startup(self, *, historical=False):
        import forks_archive as archive
        import forks_selection as selection
        import forks_events as events
        import forks_folds as graph
        # Archive admission writes one receipt at a time, no TEMP tables.
        with _memory_subjournal(self.db):
            archive.startup(self, historical=historical)
        import archive_repair
        archive_repair.index_startup(self)
        import forks_legacy
        forks_legacy.startup(self)
        import forks_inspect
        import forks_proof
        forks_inspect.startup(self)
        with self.transaction():
            self.check()
            self.db.execute("UPDATE control SET status='loading'")
            forks_proof.startup(self)
            selection.restore(self)
            self._ready()
        # Populate the connection's bounded pager cache for the hot cut, not a
        # second Python copy which could conceal a commit by another process.
        place = self._control()['place']
        events.hot(self.db, place)
        graph.summary(self.db, place, self._control()['budget'])

    def _control(self):
        return self.db.execute('SELECT * FROM control WHERE id=1').fetchone()

    @contextlib.contextmanager
    def transaction(self, *, importing=False):
        with self.lock:
            if hasattr(self, 'incarnation') and not self.db.in_transaction:
                self._resume_append(self._control())
            if self.db.in_transaction:
                raise sqlite3.OperationalError('cannot start a transaction within a transaction')
            try:
                with _memory_subjournal(self.db) if importing else contextlib.nullcontext():
                    self.db.execute('BEGIN IMMEDIATE')
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def _resume_append(self, row):
        if row and row['status'] == 'append' and not getattr(self, '_recovering', False):
            self._recovering = True
            try:
                self._recover(row)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise RuntimeError('interrupted Life write requires reconciliation') from exc
            finally:
                self._recovering = False
            return self._control()
        return row

    def check(self, chat=None):
        import memory_life as ml
        with self.lock:
            row = self._resume_append(self._control())
            if not row or row['status'] != 'ready' or ml.MEM_DIR.resolve() != self.root:
                raise RuntimeError('Life projection absent or stale: reconciliation required')
            if row['intent'] != self._verified:
                # Another v11 writer may have cleared or renewed the receipt.
                value = row['intent']
                self._verified = value if value and value == self._receipt() else None
            if chat is not None:
                self.resolve(chat)
            return row

    def resolve(self, chat):
        import memory_life as ml
        import forks_events as events
        chat = str(chat)
        if self._resolve is not None:
            return self._resolve(chat)
        # SQL owns routes, not legacy cursor filenames. adopt_place temporarily
        # pins a cursor key under its write guard, even for an absorbed alias.
        place = str(ml._place_key_live(chat))
        events.check_route(chat, place)
        row = self.db.execute('SELECT place FROM route WHERE chat=?', (chat,)).fetchone()
        if row and row[0] != place:
            raise RuntimeError('place changed: migrate the affected route offline')
        return place

    def _guards(self):
        # A ready control row has no outstanding append. Reuse its otherwise
        # empty intent slot; older writers clear it. Leaving ready discards
        # the receipt even if someone later resets status by hand. A genuine
        # append replaces it with the JSON recovery intent in the same UPDATE.
        self.db.execute('''CREATE TRIGGER IF NOT EXISTS forget_check AFTER UPDATE OF status ON control
            WHEN new.status!='ready' AND new.intent LIKE 'checked:%'
            BEGIN UPDATE control SET intent=NULL WHERE id=1; END''')
        # The derived archive and search have their own admission protocol.
        for table, in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if table.startswith('gc_match'):
                continue
            if table not in ('archive_head','archive_receipt','promotion','pressure','ev','shift','locator','route','source','revision','retirement','fold') and not table.startswith(('gc_', 'fold_', 'selection_', 'history_', 'proof_')):
                continue
            name = table.replace('"', '""')
            for op in ('INSERT', 'UPDATE', 'DELETE'):
                self.db.execute(f'''CREATE TRIGGER IF NOT EXISTS "guard_{name}_{op}" AFTER {op} ON "{name}"
                  WHEN (SELECT status FROM control WHERE id=1)='ready'
                  BEGIN UPDATE control SET status='stale' WHERE id=1; END''')

    def _ready(self):
        self.db.execute("UPDATE control SET status='ready',intent=? WHERE id=1",
                        (self._verified if self.db.in_transaction else None,))

    def _key(self, path):
        return path.resolve().relative_to(self.root).as_posix()

    def seal(self, path, raw):
        self.db.execute('INSERT OR REPLACE INTO source VALUES(?,?,?)',
                        (self._key(path), len(raw), hashlib.sha256(raw).digest()))

    def _scan(self, *, compare_rows=True):
        """Admission barrier: compare original bytes consumed, not a post-hoc stamp."""
        import memory_provenance as proof
        import forks_events as events
        days, paths, bindings = proof._publication_paths(self.root)
        expected = {k:(n,h) for k,n,h in self.db.execute('SELECT * FROM source')}
        count = 0
        decode = json.JSONDecoder(object_pairs_hook=unique).decode
        self.bindings = {}
        for path in days + paths + ([bindings] if bindings else []):
            if path.suffix == '.jsonl':
                size, digest = 0, b''
                with path.open('rb') as stream:
                    for raw in stream:
                        if compare_rows:
                            # Deep verification only. Import read these rows
                            # itself; a guarded reopen checks their line chain.
                            text = raw.decode('utf8')
                            rec = decode(text)
                            ev = self.db.execute('''SELECT e.body,l.day,l.offset,l.size,l.digest
                                FROM ev e JOIN locator l USING(id) WHERE e.id=?''',(rec['id'],)).fetchone()
                            # Compact JSON normally matches byte for byte. Older
                            # journals may use whitespace or escaped Unicode.
                            if (ev is None or ev[1:] != (path.name,size,len(raw),hashlib.sha256(raw).hexdigest())
                                    or (ev[0] + '\n' != text and ev[0] != events.encode(rec))):
                                raise RuntimeError('restored event or locator mismatch')
                        count += 1
                        digest = _hash(digest, raw)
                        size += len(raw)
            else:
                raw = path.read_bytes()
                size, digest = len(raw), hashlib.sha256(raw).digest()
            if expected.pop(self._key(path), None) != (size, digest):
                raise RuntimeError('canonical file changed during or since import')
            if path == bindings:
                self.bindings = json.loads(raw, object_pairs_hook=unique)
        if expected:
            raise RuntimeError('missing canonical files')
        for table in ('ev','locator'):
            if self.db.execute('SELECT count(*) FROM '+table).fetchone()[0] != count:
                raise RuntimeError('incomplete event projection')
        events.validate_bindings(self.bindings)
        for chat, place in self.db.execute('SELECT chat,place FROM route'):
            if self.resolve(chat) != place:
                raise RuntimeError('route changed during or since import')

    def _check_graph(self):
        import forks_proof
        # Even a restored partial dump with recreated triggers must not silently
        # lose reverse edges. Verify direct edge identity, not just counts.
        import memory_life as ml
        import memory_provenance as proof
        _, paths, _ = proof._publication_paths(self.root)
        count = 0
        legacy = 0
        for path in paths:
            meta, text = ml._read_compact_candidate(path, ml.read_artifact_meta(path)['chat_id'])
            cid = meta['id']
            saved = self.db.execute('SELECT meta,recap,place FROM fold_legacy WHERE id=?',(cid,)).fetchone()
            if meta['legacy'] or saved:
                if not saved or json.loads(saved[0]) != meta or saved[1] != text or saved[2] != self.resolve(meta['chat_id']):
                    raise RuntimeError('restored archive-only compact mismatch')
                legacy += 1
                continue
            body = self.db.execute('SELECT meta,recap FROM fold_body WHERE id=?', (cid,)).fetchone()
            if not body or json.loads(body[0]) != meta or body[1] != text:
                raise RuntimeError('restored compact mismatch')
            edges = {(kind, src) for kind, key in [('event','source_event_ids'),('fold','source_compact_ids')] for src in meta[key]}
            actual = {tuple(r) for r in self.db.execute('SELECT kind,source FROM fold_edge WHERE parent=?',(cid,))}
            if actual != edges:
                raise RuntimeError('restored compact links mismatch')
            forks_proof.verify_fold(self.db, meta)
            count += len(edges)
        for table, expected in [('fold_edge',count),('fold',len(paths)-legacy),
                                ('proof_fold',len(paths)-legacy),
                                ('fold_body',len(paths)-legacy),('fold_legacy',legacy)]:
            if self.db.execute('SELECT count(*) FROM '+table).fetchone()[0] != expected:
                raise RuntimeError('incomplete graph')

    def _locate(self, rec, day, offset, raw):
        self.db.execute('INSERT INTO locator VALUES(?,?,?,?,?)',
                        (rec['id'], day, offset, len(raw), hashlib.sha256(raw).hexdigest()))

    def _check_cursor(self, place, path=None):
        import memory_life as ml
        path = path or ml._state_path(place)
        try:
            state = json.loads(path.read_bytes(), object_pairs_hook=unique)
        except FileNotFoundError:
            return
        if (not isinstance(state, dict) or not isinstance(state.get('chat_id'), str)
                or ml._safe(state['chat_id']) != path.stem or self.resolve(state['chat_id']) != place
                or not isinstance(state.get('hot'), list)):
            raise ValueError('invalid state')
        for item in state['hot']:
            if not isinstance(item, dict):
                raise ValueError('invalid state row')
            row = self.db.execute('SELECT body FROM ev WHERE id=? AND place=?',(item.get('id'),place)).fetchone()
            rec = json.loads(row[0]) if row else {}
            if not row or any(str(rec.get(a) or '') != str(item.get(b) or '') for a,b in
                              [('text','line'),('source_id','source_id'),('direction','direction')]):
                raise ValueError('unreconciled bytes in old cursor')

    def import_room(self, place, budget=7000, *, legacy_cut=False, progress=None):
        """Import all rooms together. ``place`` chooses the initial warm cut."""
        import memory_life as ml
        import memory_provenance as proof
        import forks_import
        import forks_events as ev
        import forks_history
        import forks_folds as graph
        with self.lock:
            with self.transaction(importing=True):
                self.incarnation = uuid.uuid4().hex
                self.db.execute("INSERT INTO control VALUES(1,?,?,?,'loading',NULL,?)",
                                (None,str(place),budget,self.incarnation))
                days, paths, bindings = proof._publication_paths(self.root)
                if bindings:
                    raw = bindings.read_bytes()
                    self.bindings = json.loads(raw, object_pairs_hook=unique)
                    ev.validate_bindings(self.bindings)
                    self.seal(bindings,raw)
                bound, resolver = ml._place_read_resolver()
                if bound != self.bindings:
                    raise ValueError('binding reader disagrees with original')
                routes = {}
                def resolve(chat):
                    key = str(chat)
                    if key not in routes:
                        route = str(resolver(key))
                        ev.check_route(key,route)
                        routes[key] = route
                        self.db.execute('INSERT INTO route VALUES(?,?)',(key,route))
                    return routes[key]
                self._resolve = resolve
                try:
                    resolve(place)
                    for alias in self.bindings:
                        resolve(alias)
                    decode = json.JSONDecoder(object_pairs_hook=unique).decode
                    if progress:
                        total = sum(day.stat().st_size for day in days) or 1
                        consumed = 0
                    for day in days:
                        offset, digest = 0, b''
                        with day.open('rb') as stream:
                            for line in stream:
                                text = line.decode('utf8')
                                # JSONL is delimited by LF, not Unicode line breaks
                                # embedded in a valid JSON string in older journals.
                                # json.loads still rejects multiple objects per line.
                                rec = decode(text)
                                if not line.endswith(b'\n') or rec['ts'][:10] != day.stem:
                                    raise ValueError('bad day or partial row')
                                room = resolve(rec['chat_id']) if rec['kind']=='conversation_message' else None
                                lost = ev.put(self.db,room,rec,journal_order=True)
                                self._shift(rec)
                                self._locate(rec,day.name,offset,line)
                                forks_history.put(self.db,room,rec,lost)
                                offset += len(line)
                                digest = _hash(digest,line)
                                if progress:
                                    consumed += len(line)
                                    progress(5 + 45 * consumed // total, 'events')
                        self.db.execute('INSERT INTO source VALUES(?,?,?)',(self._key(day),offset,digest))
                    if progress:
                        progress(50, 'folds')
                    places = forks_import.load_folds(self,paths,legacy_cut=legacy_cut,progress=progress)
                    if progress:
                        progress(75, 'seal')
                    for path in ml.STATE_DIR.glob('*.json'):
                        if ml.is_state_file(path):
                            key = json.loads(path.read_bytes(),object_pairs_hook=unique)['chat_id']
                            self._check_cursor(resolve(key),path)
                    for room in set(routes.values()) | places:
                        self._check_cursor(room)
                        members = sorted({room} | {k for k,v in self.bindings.items() if v == room})
                        graph.prime(self.db,room,budget,members=members)
                finally:
                    self._resolve = None
                self._scan(compare_rows=False)
                self._guards()
                self._ready()
            self._startup(historical=legacy_cut)

    def invalidate(self):
        with self.lock:
            self.db.execute("UPDATE control SET status='stale' WHERE id=1")

    def select(self, place, selection, *, follow_current=False):
        import forks_selection
        return forks_selection.select(self,self.resolve(place),selection,follow_current=follow_current)

    def hints(self, place, query):
        import forks_selection
        # Keep the wake key: its live Telegram scope can be narrower than the binding.
        return forks_selection.hints(self, place, query)

    def revoke(self, place, eid):
        import forks_selection
        return forks_selection.revoke(self,self.resolve(place),eid)

    def extend(self, place, selection, *, follow_current=False):
        import forks_selection
        with self.lock:
            return forks_selection.extend(self,self.resolve(place),selection,follow_current=follow_current)

    def generation(self, place):
        with self.lock:
            self.check(place)
            row = self.db.execute('SELECT generation FROM revision WHERE place=?',(self.resolve(place),)).fetchone()
            return row[0] if row else 0

    def retirement(self, peer):
        """Retired evidence, not merely a new fold over still-valid speech.

        An epoch can display a sibling's opener or reply by archive proof;
        Telegram revision ownership is peer-wide, not per Life place.
        """
        with self.lock:
            self.check(peer)
            row = self.db.execute('SELECT generation FROM retirement WHERE peer=?', (str(peer),)).fetchone()
            return row[0] if row else 0

    def _bump(self, place, *, retire=True):
        self.db.execute('INSERT INTO revision VALUES(?,1) ON CONFLICT(place) DO UPDATE SET generation=generation+1',(place,))
        if retire:
            self.db.execute('INSERT INTO retirement VALUES(?,1) ON CONFLICT(peer) DO UPDATE SET generation=generation+1',
                            (str(place).partition('__topic__')[0],))

    def _project(self, rec, place):
        import forks_events as ev
        import forks_folds as graph
        import forks_selection as selection
        if place is not None:
            self.db.execute('INSERT OR IGNORE INTO route VALUES(?,?)',(rec['chat_id'],place))
        import forks_archive
        lost = ev.put(self.db,place,rec,journal_order=True)
        import forks_history
        forks_history.put(self.db,place,rec,lost)
        forks_archive.note_life(self.db,rec)
        self._shift(rec)
        if rec['kind'] == 'memory_compact_refresh':
            import forks_inspect
            forks_inspect.note_receipt(self,rec)
        if place and not lost:
            import memory_provenance as proof
            if proof.telegram_revision_kind(rec) in ('edit','delete'):
                self._bump(place)
        if lost:
            graph.invalidate(self.db, lost)
            selection.invalidate(self, lost)
            for target in {place} | {self.db.execute('SELECT place FROM ev WHERE id=?',(eid,)).fetchone()[0] for eid in lost}:
                self._bump(target)

    def _shift(self, rec):
        if rec.get('kind') == 'reflection_run':
            import forks_proof
            forks_proof.note_run(self.db,rec)
        if rec.get('kind') in ('artifact_receipt','run_episode') and rec.get('source_id'):
            self.db.execute('INSERT INTO promotion VALUES(?,?,?,?)',
                            (rec['kind'],rec['source_id'],rec['ts'],rec['id']))
        if rec.get('chat_id') is None:
            import identity
            import memory_life as ml
            if rec['kind'] in identity._SHIFT_KINDS or rec['kind'] == 'brain_switch':
                lane = 'brain' if rec['kind'] == 'brain_switch' else 'identity'
                self.db.execute('INSERT INTO shift VALUES (?,?,?)', (lane, ml._epoch(rec['ts']), rec['id']))

    def recent_shifts(self, n, *, lane='identity'):
        with self.lock:
            self.check()
            rows = self.db.execute('''SELECT body FROM shift s CROSS JOIN ev e ON e.id=s.id
                                      WHERE s.lane=? ORDER BY s.ts DESC, s.id DESC LIMIT ?''',
                                   (lane, n if n > 0 else -1)).fetchall()
            return [json.loads(r[0]) for r in reversed(rows)][-n:]

    def _finish_append(self, path, offset, raw, place):
        key = self._key(path)
        source = self.db.execute('SELECT size,digest FROM source WHERE path=?',(key,)).fetchone()
        if offset != (source[0] if source else 0):
            raise RuntimeError('unaccounted Life append')
        rec = json.loads(raw,object_pairs_hook=unique)
        self._locate(rec,path.name,offset,raw)
        self._project(rec,place)
        self.db.execute('INSERT OR REPLACE INTO source VALUES(?,?,?)',
                        (key,offset+len(raw),_hash(source[1] if source else b'',raw)))

    def _recover(self, state):
        import memory_life as ml
        self._verified = None
        name, offset, size, digest, place = json.loads(state['intent'])
        if Path(name).name != name or not name.endswith('.jsonl'):
            raise ValueError('invalid append target')
        path = ml.EVENTS_DIR / name
        with self.lock:
            if path.exists():
                with path.open('rb') as f:
                    if f.seek(0, os.SEEK_END) < offset:
                        raise ValueError('truncated day')
                    f.seek(offset)
                    tail = f.read(size + 1)
            elif offset:
                raise ValueError('missing day')
            else:
                tail = b''
            self.db.execute('BEGIN IMMEDIATE')
            try:
                if tail:
                    if len(tail) != size or hashlib.sha256(tail).hexdigest() != digest:
                        raise ValueError('unknown tail; keep for reconciliation')
                    _sync(path)
                    self._finish_append(path,offset,tail,place)
                elif not offset and path.exists():
                    _sync(path)
                    self.db.execute('INSERT OR IGNORE INTO source VALUES(?,?,?)',(self._key(path),0,b''))
                self._ready()
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def append(self, rec, path, payload, write):
        import forks_events as ev
        with self.lock:
            self.check()
            parsed = json.loads(payload, object_pairs_hook=unique)
            if parsed['ts'][:10] != path.stem:
                raise ValueError('wrong journal day')
            place = self.resolve(parsed['chat_id']) if parsed['kind']=='conversation_message' else None
            if place is not None:
                import forks_archive
                import memory_provenance as proof
                import forks_service
                forks_service.check_append(self, place, parsed)
                if proof.telegram_revision_kind(parsed) != 'delete':
                    forks_archive.check_speech(self.db, proof.telegram_message_key(parsed))
            self.db.execute('BEGIN IMMEDIATE')
            try:
                ev.put(self.db,place,parsed,journal_order=True)
            finally:
                self.db.rollback()
            offset = path.stat().st_size if path.exists() else 0
            expected = self.db.execute('SELECT size FROM source WHERE path=?',(self._key(path),)).fetchone()
            if offset != (expected[0] if expected else 0):
                self.invalidate()
                raise RuntimeError('uncoordinated journal change')
            proof = [path.name,offset,len(payload),hashlib.sha256(payload).hexdigest(),place]
            self.db.execute("UPDATE control SET status='append',intent=? WHERE id=1", (json.dumps(proof),))
            write()
            _sync(path)
            with path.open('rb') as stream:
                stream.seek(offset)
                if stream.read(len(payload)+1) != payload:
                    raise RuntimeError('ambiguous canonical append')
            # This transaction owns the intent; do not auto-recover it here.
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self._finish_append(path,offset,payload,place)
                self._ready()
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def duplicate(self, chat, key):
        import forks_events as ev
        with self.lock:
            self.check(chat)
            return ev.dedupe(self.db, self.resolve(chat), key) if key else None

    def published(self, chat, target, staged, *, expected=None):
        import memory_life as ml
        import forks_folds as graph
        with self.lock:
            row = self.check(chat)
            place = self.resolve(chat)
            dirty = ml._state_path(place).with_suffix('.dirty')
            dirty.parent.mkdir(parents=True, exist_ok=True)
            dirty.touch()
            self.invalidate()
            try:
                os.link(staged,target)
            except OSError:
                self._ready()
                raise
            try:
                _sync(target)
                import forks_import
                with self.transaction():
                    import forks_compact
                    meta, text = forks_import.read_fold(self,target)
                    if meta['chat_id'] != str(chat) or (expected is not None and target.read_bytes() != expected):
                        raise ValueError('published bytes differ from validated draft')
                    if not graph.put(self.db,place,meta,text):
                        raise ValueError('published compact requires reconciliation')
                    forks_compact.index(self.db,place,meta)
                    import forks_proof
                    forks_proof.index_fold(self.db,meta)
                    graph.prime(self.db,place,row['budget'])
                    self._bump(place, retire=False)
                    self._ready()
            except Exception as exc:
                raise LinkedButUnconfirmed(str(target)) from exc

    @frame_language.pinned
    def snapshot(self, chat_id, *, peer_id, topic_id, whole_room, members,
                 summary_max_chars, occurrences):
        import memory_life as ml
        import forks_events as ev
        import forks_folds as graph
        with self.transaction():
            self.check(chat_id)
            place = self.resolve(chat_id)
            shared = ml._shared_epoch_root(chat_id,place,peer_id,topic_id if whole_room else None)
            import forks_botapi
            if forks_botapi.present(self.db, place) or (shared and forks_botapi.present(self.db, shared)):
                raise RuntimeError('Desk mirror requires a scoped account snapshot')
            hot = ev.hot(self.db,place,shared_room=shared)
            covered,current,joins = ev.joins(self.db,place,str(peer_id),hot,occurrences,shared_room=shared)
            import forks_compact
            summary = forks_compact.scoped_summary(self, place, str(chat_id), summary_max_chars)
            data = dict(place=place, hot=hot, covered_event_ids=covered, current_event_ids=current,
                        boundary=graph.boundary(self.db,place,shared_room=shared),summary=summary)
            if shared:
                data['shared_room'] = shared
                sep = '\n\n[' + frame_language.text('life.shared') + ']\n' if summary else ''
                remaining = summary_max_chars-len(summary)-len(sep)
                if remaining > len(ml._CONTINUITY_WARNING)+128:
                    extra = graph.summary(self.db,shared,remaining)
                    if extra:
                        data['summary'] += sep+extra
            return data, joins

    def offer_state(self, place):
        import forks_events as ev
        import memory_life as ml
        with self.lock:
            self.check(place)
            hot = ev.hot(self.db, place)
            for item in hot:
                item['tokens'] = ml.estimate_tokens(item['line'])
            due = self.db.execute('SELECT 1 FROM pressure WHERE place=? AND n>=? LIMIT 1',
                                  (place, ml.TIER_HI)).fetchone()
            return hot, bool(due)

    def stale_candidate(self, place):
        import forks_inspect
        with forks_inspect.cut(self,place) as resolved:
            return forks_inspect.has_debt(self.db,resolved)

    def replace_recap(self, place, meta, path, staged):
        import forks_folds as graph
        import forks_import
        import memory_life as ml
        with self.lock:
            self.check(place)
            # A source seal also exists for rejected historical files. Only an
            # admitted graph member, at its own canonical path, is writable.
            admitted = self.db.execute('''SELECT b.meta FROM fold f JOIN fold_body b ON b.id=f.id
                                          WHERE f.id=? AND f.place=?''', (meta['id'],place)).fetchone()
            if (not admitted or json.loads(admitted[0]) != meta or path != ml.BASE / meta['path']
                    or path.resolve() != path or staged != path.with_suffix('.md.tmp') or staged.resolve() != staged):
                raise ValueError('not an admitted compact rewrite')
            expected = self.db.execute('SELECT digest FROM source WHERE path=?',(self._key(path),)).fetchone()
            if not expected or expected[0] != hashlib.sha256(path.read_bytes()).digest():
                raise RuntimeError('recap source changed')
            self.invalidate()
            staged.replace(path)
            _sync(path)
            with self.transaction():
                new_meta, text = forks_import.read_fold(self,path)
                if new_meta != meta:
                    raise ValueError('recap identity changed')
                graph.rewrite(self.db,place,meta,text)
                self._bump(place)
                self._ready()
