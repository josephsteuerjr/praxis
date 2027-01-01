"""Explicit process-wide cutover of Life's readers and writers (local disk).

Stop the supervisor, runner, mailbot and other writers, back up the canonical
memory tree, then use ``python -m forks_service enable --offline``. Both services
read the *same* durable marker; missing/invalid SQL never selects legacy. Before
installing old code run ``rollback --offline`` using the NEW code, and wait for
success. This command cannot fence binaries that predate the protocol. A return
from legacy requires another verified enable, or explicit offline rebuild if the
originals changed. Never rename a SQLite file by hand under a running service.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import threading

from core.file_state import replace_text, sync_directory
from forks_io import acquire, sync_file

_LOCAL = threading.local()
_BOUND_ACCOUNT = ''
DESKTOP_UPGRADE = 1
DESKTOP_SWITCH = 1


def bind_account(account):
    """Desktop admission supplies the bot's numeric ID, never its secret."""
    global _BOUND_ACCOUNT
    if not isinstance(account, str) or not re.fullmatch(r'(?:[1-9][0-9]{0,19})?', account):
        raise ValueError('invalid Bot API account')
    import forks_runtime
    store = forks_runtime._CURRENT
    if store is not None:
        with store.lock:
            store.check()
            if _BOUND_ACCOUNT and account != _BOUND_ACCOUNT:
                raise RuntimeError('Telegram account changed; restart on a compatible profile')
            _check_accounts(store, account)
            _BOUND_ACCOUNT = account
    else:
        _BOUND_ACCOUNT = account


def _legacy_dm(db, place, scope):
    # Before account stamps, the edition wrote a bare message number and
    # an unqualified dedupe key. Keep these originals in the legacy namespace;
    # they are not evidence of delivery to any identified account.
    if scope != 'botapi:legacy:' + place:
        return False
    for raw, mid in db.execute('SELECT body,mid FROM ev WHERE place=? AND peer=?', (place, scope)):
        row = json.loads(raw)
        if (row['source'] != 'botapi' or row['meta'].get('is_dm') is not True
                or 'telegram_account' in row['meta'] or not mid or row['source_id'] != str(mid)
                or row['direction'] not in ('in', 'out')
                or row.get('dedupe_key') != f"botapi:{place}:{mid}:{row['direction']}"):
            return False
    return True


def _check_accounts(store, account):
    """The DM hot ring and historical recaps predate account partitions.

    A second owner cannot inherit them, even though revision elections are
    already namespaced. An offline reader without Telegram can still verify
    and roll back a single unambiguous archive. Groups have a separate
    account-, audience- and topic-qualified snapshot and fold path.
    """
    db = store.db
    accounts = set()
    for place, scope in db.execute("SELECT DISTINCT place,peer FROM ev WHERE peer GLOB 'botapi:*'"):
        if not place or not place.isdecimal():
            continue
        ident = scope.split(':', 2)[1]
        if re.fullmatch(r'[1-9][0-9]{0,19}', ident) and scope == f'botapi:{ident}:{place}':
            accounts.add(ident)
        elif not _legacy_dm(db, place, scope):
            raise RuntimeError('unidentified Bot API DM; reconcile the profile offline')
        if (len(accounts) > 1 or account and accounts and account not in accounts
                or db.execute('SELECT 1 FROM ev WHERE peer=? AND mid IS NOT NULL LIMIT 1',
                              (place,)).fetchone()):
            raise RuntimeError('mixed Telegram DM identities; reconcile the profile offline')


def check_append(store, place, event):
    if not place.isdecimal():
        return
    if (str(event.get('source')).casefold() == 'botapi' or
            event.get('source') == 'window' and event.get('meta', {}).get('telegram_account')):
        if (not _BOUND_ACCOUNT or event.get('meta', {}).get('telegram_account') != _BOUND_ACCOUNT
                or store.db.execute('SELECT 1 FROM ev WHERE peer=? AND mid IS NOT NULL LIMIT 1',
                                    (place,)).fetchone()):
            raise RuntimeError('Bot API DM identity mismatch')
    elif event.get('source') == 'telegram' and store.db.execute(
            "SELECT 1 FROM ev WHERE place=? AND peer GLOB 'botapi:*' LIMIT 1", (place,)).fetchone():
        raise RuntimeError('mixed Telegram DM identities')


def _root() -> Path:
    # active() is called even during import; do not import Life here.
    root = getattr(sys.modules.get('memory_life'), 'MEM_DIR', None)
    if root is None:
        root = Path(os.environ.get('PRAXIS_BASE') or Path(__file__).resolve().parent) / 'memory'
    return root


def _mode(root):
    try:
        marker = (root / '.state' / 'forks.mode').read_bytes()
    except FileNotFoundError:
        # An enrolled service lock witnesses a previous cutover, even after
        # losing both the mode marker and the disposable projection.
        try:
            enrolled = (root / '.state' / 'forks.service').stat().st_size
        except FileNotFoundError:
            enrolled = 0
        if enrolled or any((root / '.state' / name).exists() for name in
                           ('forks.epoch', 'forks.archive-only.json', 'forks.dated.json')):
            raise RuntimeError('missing forks.mode; restore marker from backup')
        return 'off'
    if marker not in (b'active\n', b'rollback\n', b'legacy\n'):
        raise RuntimeError('unrecognized forks.mode; reconcile offline')
    return marker.decode('ascii').strip()


def require_writer():
    """Called from forks_runtime.active when this process has no projection."""
    root = _root()
    if getattr(_LOCAL, 'opening', None) != root and _mode(root) in ('active', 'rollback'):
        raise RuntimeError('forks requires an activated service or offline maintenance')


@contextlib.contextmanager
def _opening(root):
    # Startup may read legacy cursors while proving the projection. Exempt only
    # this synchronous thread and root, never the subsequent async service.
    previous = getattr(_LOCAL, 'opening', None)
    _LOCAL.opening = root
    try:
        yield
    finally:
        _LOCAL.opening = previous


@contextlib.contextmanager
def _lease(root, *, offline):
    # Separate from the projection lock: even a LEGACY runner between writes
    # must prevent a migration and an active mailbot must prevent a rollback.
    directory = root / '.state'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        lease = stack.enter_context((directory / 'forks.service').open('ab'))
        # Windows range locks are mandatory. Keep the dated receipt readable
        # on its own descriptor throughout exclusive offline verification.
        lock = (stack.enter_context((directory / 'forks.service.lock').open('ab'))
                if os.name == 'nt' else lease)
        try:
            acquire(lock, exclusive=offline)
        except BlockingIOError as exc:
            raise RuntimeError('forks service or maintenance in progress') from exc
        yield lease


@contextlib.contextmanager
def service():
    """Own the lease until asyncio.run has drained pending executor threads."""
    import forks_runtime as fr
    root = _root()
    with _lease(root, offline=False), contextlib.ExitStack() as stack:
        mode = _mode(root)
        if mode == 'rollback':
            raise RuntimeError('interrupted rollback: finish offline before service start')
        if mode == 'legacy':
            import forks_dated
            forks_dated.file_receipt(root)
        if mode != 'active':
            yield None
            return
        with _opening(root):
            budget = int(os.environ.get('PRAXIS_FORKS_HINT_CHARS', '0'))
            if budget < 0:
                raise ValueError('negative hint budget')
            store = stack.enter_context(fr.Store(hint_budget=budget, fast=True))
            with store.lock:
                _check_accounts(store, _BOUND_ACCOUNT)
            _active_epoch(root, store)
            stack.enter_context(fr.activate(store))
        yield store


@contextlib.contextmanager
def runner():
    """Signal storage refusal separately to bootguard, only during admission."""
    with contextlib.ExitStack() as stack:
        try:
            store = stack.enter_context(service())
            if store is not None:
                # The runner hydrates its mirrors before its first scoped
                # tape read. Finish interrupted revisions before that read,
                # using the normal lock order and exact Life admission.
                import forks_archive
                with store.lock:
                    peers = list(store.db.execute('SELECT DISTINCT peer FROM archive_receipt '
                                                  'WHERE pending=1 AND revision=1'))
                for peer, in peers:
                    with forks_archive.cut_guard(store, peer):
                        pass
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            logging.getLogger('praxis-life').critical(
                'Memory service startup failed (%s); verify offline', type(exc).__name__)
            raise SystemExit(78) from exc
        if store is not None:
            import forks_semantic
            forks_semantic.start(store)
        yield store


def _buffers(root):
    """Mirrors the old runner will actually hydrate, grouped by Life cursor.

    A places.json binding can outlive the mutable Telegram registry. The new
    runner honours it, but an older binary can revive that alias on downgrade.
    """
    import memory_life as ml
    import telegram_routes as routes
    groups = defaultdict(list)
    for path in _files(root / '.buffers'):
        place = ml.place_key(path.stem)
        if place == path.stem or (routes.place_of(path.stem) or path.stem) == path.stem:
            groups[place].append(path)
    return groups


def _files(directory):
    # glob can silently treat permission and enumeration errors as absence.
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return []
    return [p for p in entries if p.suffix == '.json']


def _check_bootstrap(root):
    import memory_life as ml
    for place in _buffers(root):
        if not ml._load_state(place).get('bootstrap_v1'):
            raise RuntimeError('finish legacy buffer migration before enabling forks')


def _check_return(store):
    """A legacy writer may have changed only the cursor since rollback."""
    import memory_life as ml
    for path in _files(ml.STATE_DIR):
        if ml.is_state_file(path):
            key = json.loads(path.read_bytes())['chat_id']
            store._check_cursor(store.resolve(key), path)
    # is_state_file intentionally ignores foreign files in this shared
    # directory. A malformed cursor on a known route must still fail closed.
    for place, in store.db.execute('SELECT DISTINCT place FROM route'):
        store._check_cursor(place)


def _drained(root):
    try:
        wakes = json.loads((root / '.state' / 'group_wakes.json').read_bytes())
    except FileNotFoundError:
        return
    if (not isinstance(wakes, dict) or wakes.get('schema') != 'praxis.group-wakes.v1' or wakes.get('current') != {}
            or wakes.get('waiting') != {}):
        raise RuntimeError('drain pending group wakes before rolling back to an older reader')


def _backup(root, backup, path):
    target = backup / path.relative_to(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Backup + atomic replace, never rename-away + create. Retrying after a
    # crash must still see the cursor (including its migration receipt), the
    # mirror, and any pending epoch flip in one of the two complete versions.
    os.link(path, target)
    sync_directory(target.parent)


def _sql_epoch(root, incarnation):
    if not re.fullmatch('[0-9a-f]{32}', incarnation):
        raise RuntimeError('invalid epoch incarnation')
    return root / '.state' / 'epoch' / ('sql-' + incarnation)


def _active_epoch(root, store=None):
    # The projection can be lost, or replaced before a rebuild finishes. The
    # pointer, not SQLite or directory timestamps, names the last complete set.
    try:
        incarnation = (root / '.state' / 'forks.epoch').read_text(encoding='ascii').strip()
    except FileNotFoundError as exc:
        raise RuntimeError('missing forks.epoch; restore from backup') from exc
    source = _sql_epoch(root, incarnation)
    if not source.is_dir():
        raise RuntimeError('missing active epoch directory; restore from backup')
    if store is not None:
        if incarnation != store.check()['incarnation']:
            raise RuntimeError('interrupted epoch transfer; finish offline before service start')
        _archive_cut(store)
    return source


def _archive_cut(store, *, initial=False):
    """Keep the old reader's exceptions outside the disposable projection.

    Losing the DB is not permission to turn a newly damaged branch into an
    historical exception or to promote a once unproved interpretation.
    """
    path = store.root / '.state' / 'forks.archive-only.json'
    with store.lock:
        items = {}
        historical_count = 0
        import forks_dated
        if forks_dated.receipt(store.root):
            items[':dated:'] = hashlib.sha256((store.root / '.state' / forks_dated.NAME).read_bytes()).hexdigest()
        for cid, body in store.db.execute('SELECT id,meta FROM fold_legacy'):
            name = store._key(store.root.parent / json.loads(body)['path'])
            digest, = store.db.execute('SELECT digest FROM source WHERE path=?', (name,)).fetchone()
            items[cid] = digest.hex()
            historical_count += 1
        encoded = json.dumps(items, sort_keys=True, separators=(',', ':')) + '\n'
        try:
            expected = path.read_bytes()
        except FileNotFoundError:
            if not initial:
                raise RuntimeError('missing archive-only receipt; restore from backup') from None
            replace_text(path, encoded)
        else:
            if expected != encoded.encode():
                raise RuntimeError('archive-only set or bytes changed; reconcile originals offline')
    return historical_count


def _transfer_epochs(root, source, target, backup=None):
    # Under the offline lease, copy from the still-authoritative namespace.
    # Retry always starts there, even halfway through rollback. Never merge
    # fields: absence of pending in a newer record can mean it was consumed.
    if source == target:
        return
    target.mkdir(mode=0o700, exist_ok=True)
    names = {p.name for p in source.iterdir() if p.suffix == '.json'}
    for path in target.iterdir():
        if path.suffix != '.json':
            continue
        if backup is None:  # re-enable may reuse a previously active projection
            backup = Path(tempfile.mkdtemp(prefix='forks-epoch-', dir=root / '.state'))
        _backup(root, backup, path)
        if path.name not in names:
            path.unlink()
    for name in sorted(names):
        old = json.loads((source / name).read_bytes())
        if not isinstance(old, dict) or not isinstance(old.get('tape') or {}, dict):
            raise ValueError('invalid Life epoch: ' + name)
        saved = {k: old[k] for k in ('pending', 'pending_id', 'dossier_accumulator') if k in old}
        saved['n'] = max(int(old.get('n') or 0), int((old.get('tape') or {}).get('n') or 0))
        replace_text(target / name, json.dumps(saved, ensure_ascii=False))
    sync_directory(target)
    sync_directory(target.parent)


def _legacy_inputs(root):
    """One strict proof and one ordered partition for the entire offline cut.

    Keep the real legacy election per place, independent of ev.current. Include
    even rows not eligible for the proof index, e.g. oversize messages. Share
    parsed proof rows instead of keeping two full histories in memory.
    """
    import memory_life as ml
    import memory_provenance as proof
    evidence, stamp = proof.publication_evidence_index(root)
    _, resolve = ml._place_read_resolver()
    groups = defaultdict(list)
    for path, *_ in stamp:
        if path.suffix != '.jsonl':
            continue
        consumed = hashlib.sha256()
        size = 0
        with path.open('rb') as stream:
            for raw in stream:
                consumed.update(raw)
                size += len(raw)
                row = json.loads(raw)
                if row['kind'] == 'conversation_message':
                    grouped = groups[resolve(row['chat_id'])]
                    grouped.append(evidence['events'].get(row['id'], row))
        if (size, consumed.hexdigest()) != evidence[proof._PUBLICATION_READ_EVENTS][path.as_posix()]:
            raise proof.PublicationEvidenceChanged('journal changed while partitioning legacy input')
    if stamp != proof.publication_evidence_stamp(root):
        raise proof.PublicationEvidenceChanged('legacy input changed during partition')
    for rows in groups.values():
        rows.sort(key=lambda r: (ml._epoch(r['ts']), r['id']))
    return evidence, groups


class IncompatibleCut(RuntimeError):
    """Aggregate diagnostics only. Neither source is silently made authoritative."""

    def __init__(self, counts):
        self.counts = counts
        super().__init__('reconcile before enabling forks: ' + json.dumps(counts, sort_keys=True))


def _check_cutover(store):
    """Detect pre-existing downgrade conflicts before the first active read.

    Only offline, after verification. Replay the legacy election in (ts,id)
    order per place and Telegram id; keep only one lineage in RAM. Non-Telegram
    rows have no competing revisions. Never replay an old pending receipt just
    because the new reader knows how to recover *new* interrupted appends.
    """
    from collections import Counter
    from itertools import groupby
    import forks_archive as ar
    import group_context as gc
    import memory_provenance as proof
    db = store.db
    counts = Counter()
    import forks_dated
    copies = forks_dated.mirrors(store, forks_dated.receipt(store.root))
    rows = db.execute('SELECT place,mid,current,body FROM ev WHERE mid IS NOT NULL '
                      'ORDER BY place,mid,ts,id')
    for _, lineage in groupby(rows, lambda r: (r[0], r[1])):
        versions = [(current, json.loads(body)) for _, _, current, body in lineage]
        current = {r['id'] for active, r in versions if active}
        legacy = {r['id'] for r in proof.current_conversation_events(r for _, r in versions)}
        legacy -= copies
        if current != legacy:
            counts['legacy_only_ids'] += len(legacy - current)
            counts['canonical_only_ids'] += len(current - legacy)
    for peer, mid, body in db.execute('SELECT peer,mid,body FROM archive_receipt '
                                      'WHERE pending=1 AND revision=1'):
        counts['pending_revisions'] += 1
        row = json.loads(body)
        winner, _, _ = ar._winner(db, (peer, mid))
        sig = gc.epoch_life_signature(row)
        if sig:
            key = f'telegram:{ar._chat(peer, row)}:{sig[0]}:{sig[1]}'
            if db.execute('SELECT 1 FROM ev WHERE peer=? AND mid=? AND dedupe=? LIMIT 1',
                          (peer, mid, key)).fetchone():
                counts['pending_duplicate_key'] += 1
        if not winner:
            counts['pending_without_winner'] += 1
            continue
        deleted = row['kind'] == 'deletion'
        rank = proof._rank_fields('delete' if deleted else 'edit',
                                  row.get('deleted_at' if deleted else 'edited_at'),
                                  int(row.get('revision_order') or 0), None)[:4]
        old = proof._revision_rank(winner)[1][:4]
        counts['pending_newer' if rank > old else 'pending_older' if rank < old else 'pending_tied'] += 1
    if counts:
        raise IncompatibleCut(dict(counts))


def _legacy(root, store, source):
    import forks_archive
    import forks_events
    import forks_proof
    import memory_life as ml
    # Offline and verified. Refuse a downgrade if the old reader's per-place
    # election would revive a version displaced by a different topic.
    places = {p for p, in store.db.execute('SELECT DISTINCT place FROM ev WHERE place IS NOT NULL')}
    evidence, groups = _legacy_inputs(root)
    places.update(groups)
    import memory_provenance as proof
    legacy_ids = {r['id'] for rows in groups.values() for r in proof.current_conversation_events(rows)}
    import forks_dated
    copies = forks_dated.mirrors(store, forks_dated.receipt(root))
    legacy_ids -= copies
    if legacy_ids != {eid for eid, in store.db.execute('SELECT id FROM ev WHERE current=1')}:
        raise RuntimeError('legacy hot state disagrees with current revisions (including folded sources)')
    for path in _files(ml.STATE_DIR):
        if ml.is_state_file(path):
            places.add(ml.place_key(json.loads(path.read_bytes())['chat_id']))
    paths = {ml._state_path(p): p for p in places}
    if len(paths) != len(places):
        raise RuntimeError('legacy cursor path collision')
    buffers = _buffers(root)
    if not buffers.keys() <= places:
        raise RuntimeError('unproved buffer; reconcile before rollback')
    backup = Path(tempfile.mkdtemp(prefix='forks-rollback-', dir=root / '.state'))
    formation = root / '.state' / 'life' / 'formation.json'
    if formation in paths:
        raise RuntimeError('reserved formation cursor path')
    if formation.exists():
        _backup(root, backup, formation)
    # Validate and stage one place at a time before making the first change.
    # A refusal here still permits continuing on the verified new reader.
    staged = backup / 'staged'
    staged.mkdir()
    for path, place in sorted(paths.items()):
        with ml._state_write_guard(place):
            # No new immutable bindings or other changes to originals.
            state = ml._rebuild_state_locked(place, persist=False, evidence=evidence,
                                             messages=groups.pop(place, []))
            expected = forks_events.hot(store.db, place)
            if [(r['id'], r['line']) for r in state['hot'] if r['id'] not in copies] != [(r['id'], r['line']) for r in expected]:
                raise RuntimeError('legacy hot state disagrees with current revisions')
            frontier = {r[0] for r in store.db.execute('SELECT id FROM fold WHERE place=? '
                                                       'AND presentable=1 AND shown_parents=0', (place,))}
            if {m['id'] for m in state['frontier']} != frontier:
                raise RuntimeError('legacy frontier disagrees with verified graph')
            if path.exists():
                if not ml.is_state_file(path):
                    raise RuntimeError('unknown file at legacy cursor path')
                _backup(root, backup, path)
            if place in buffers:
                # Existing mirrors had already been bootstrapped on enable;
                # newer ones are not pre-Life input either. Never append them.
                state['bootstrap_v1'] = True
                for mirror in buffers[place]:
                    _backup(root, backup, mirror)
            (staged / path.name).write_text(json.dumps(state, ensure_ascii=False), encoding='utf8')
    store.check()
    replace_text(root / '.state' / 'forks.mode', 'rollback\n')
    forks_proof.export_formation(store)
    for path, place in sorted(paths.items()):
        with ml._state_write_guard(place):
            state = json.loads((staged / path.name).read_bytes())
            ml._save_state(state)
            sync_file(path)
            if place in buffers:
                current = root / '.buffers' / path.name
                replace_text(current, json.dumps([r['line'] for r in state['hot']], ensure_ascii=False))
                # Keep obsolete aliases as evidence in the backup, not as
                # additional live routes. Publish the new mirror first.
                for mirror in buffers[place]:
                    if mirror != current:
                        mirror.unlink()
                        sync_directory(mirror.parent)
            (staged / path.name).unlink()
    staged.rmdir()
    if paths:
        sync_directory(ml.STATE_DIR)
    _transfer_epochs(root, source, root / '.state' / 'epoch', backup)
    for archive in forks_archive.archives(root / 'groups'):
        for path in (archive.with_name('MAP.md'),
                     root / '.state' / 'group_context' / (archive.parent.name + '.json')):
            if path.exists():
                _backup(root, backup, path)
                path.unlink()
                sync_directory(path.parent)
    return {'cursors': len(paths), 'backup': backup.name}


def maintain(action, *, progress=None, prepare=None, before_switch=None):
    """Run one offline transition. Never switch on an implicit rebuild."""
    root = _root()
    with _lease(root, offline=True) as lease:
        return _maintain_locked(root, lease, action, progress=progress, prepare=prepare,
                                before_switch=before_switch)


def desktop_switch(target, *, backup, before_switch):
    """One exclusive Life lease across the private snapshot, cut and re-open.

    No automatic repair. Only a *file* reader can authorize deriving a new
    projection; an interrupted rollback still requires the offline operator.
    """
    import forks_dated
    root = _root()
    with _lease(root, offline=True) as lease:
        mode = _mode(root)
        _drained(root)
        if target == 'legacy' and mode == 'active':
            _active_epoch(root)
            backup(root)
            _maintain_locked(root, lease, 'rollback')
            forks_dated.file_receipt(root)
        elif target == 'active' and mode in ('off', 'legacy'):
            if mode == 'legacy':
                # The file reader can have appended since rollback. Never
                # probe by activating its stale, possibly absent predecessor.
                if not os.fstat(lease.fileno()).st_size:
                    raise RuntimeError('Incomplete Life enrollment; finish offline first')
                forks_dated.file_receipt(root)
                backup(root)
                _maintain_locked(root, lease, 'rebuild', before_switch=before_switch)
            else:
                # First enrollment uses the same crash-safe witnesses as boot.
                _maintain_locked(root, lease, 'enable', prepare=backup,
                                 progress=lambda *_: None, before_switch=before_switch)
        else:
            raise RuntimeError('Life mode changed or unavailable')
        result = _maintain_locked(root, lease, 'verify')
        if result['mode'] != target or not result['verified']:
            raise RuntimeError('Life switch not verified')
        return result


def _maintain_locked(root, lease, action, *, progress=None, prepare=None, before_switch=None):
    import forks_dated
    import forks_runtime as fr
    marker = root / '.state' / 'forks.mode'
    with _opening(root):
        mode = _mode(root)
        if prepare is not None:
            if action != 'enable' or mode not in ('off', 'legacy'):
                raise RuntimeError('Life upgrade requires a file profile')
            if mode == 'legacy':
                # First enrollment interrupted between writing legacy and
                # active. An actual rollback retains a nonempty service pin.
                if os.fstat(lease.fileno()).st_size:
                    raise RuntimeError('Keep the selected file mode after rollback')
                mode = 'off'
            _drained(root)
        migrating = action in ('migrate-dated', 'migrate-preserving')
        if migrating:
            if mode != 'off' or (root / '.state' / 'forks2.sqlite3').exists():
                raise RuntimeError('dated migration requires a fresh offline stage')
            _drained(root)
        if action == 'verify':
            with fr.Store(exclusive=True) as store:
                store.check()
                _check_accounts(store, _BOUND_ACCOUNT)
                if mode in ('active', 'rollback'):
                    _active_epoch(root, store)
                else:
                    if mode == 'legacy':
                        _archive_cut(store)
                    _check_bootstrap(root)
                    _check_return(store)
                    _check_cutover(store)
                forks_dated.check_deletions(store.db)
        elif action == 'rollback':
            if mode not in ('active', 'rollback'):
                raise RuntimeError('rollback requires an active projection')
            _drained(root)
            with fr.Store(exclusive=True) as store:
                store.check()
                _check_accounts(store, _BOUND_ACCOUNT)
                source = _active_epoch(root)
                _archive_cut(store)
                if store.db.execute('SELECT 1 FROM archive_receipt WHERE pending=1 '
                                    'AND revision=1 LIMIT 1').fetchone():
                    raise RuntimeError('reconcile unjoined archive revisions before rollback')
                forks_dated.check_deletions(store.db)
                result = _legacy(root, store, source)
                if not os.fstat(lease.fileno()).st_size:
                    # A hard exit just after active may have preceded the pin.
                    # A completed rollback must never look like a failed import.
                    lease.write(b'enrolled\n')
                    lease.flush()
                    os.fsync(lease.fileno())
                replace_text(marker, 'legacy\n')
            return dict(result, mode='legacy', verify_on_return=True)
        elif migrating or action in ('enable', 'rebuild'):
            if mode == 'rollback' and action != 'rebuild':
                raise RuntimeError('finish interrupted rollback first')
            if mode in ('off', 'legacy'):
                _check_bootstrap(root)
                source = root / '.state' / 'epoch'
                source.mkdir(mode=0o700, exist_ok=True)
            else:
                source = _active_epoch(root)
            projection = fr.Store(exclusive=True)
            projection._rebuild = action == 'rebuild'
            if prepare is not None:
                prepare(root)
                # Preserve a failed attempt with its sidecars on explicit retry.
                projection._rebuild = projection.path.exists()
            with projection as store:
                if action == 'rebuild':
                    # Verify the replacement under the same lease, before the
                    # epoch points at it. Reopening would check the old epoch.
                    store.import_room('-1', legacy_cut=True)
                    store.verify_projection()
                elif (migrating or action == 'enable') and mode in ('off', 'legacy'):
                    if not store.db.execute('SELECT 1 FROM control WHERE id=1').fetchone():
                        store.import_room('-1', legacy_cut=True, progress=progress)
                        if prepare is not None:
                            progress(80, 'verify')
                            store.verify_projection()
                    else:
                        _check_return(store)
                store.check()
                _check_accounts(store, _BOUND_ACCOUNT)
                if migrating:
                    decisions = forks_dated.migrate(store, lease, preserve=action == 'migrate-preserving')
                else:
                    forks_dated.check_deletions(store.db, recovering=action == 'rebuild' and mode == 'active')
                if mode in ('off', 'legacy'):
                    _check_cutover(store)
                if before_switch is not None:
                    before_switch(store)
                if prepare is not None:
                    progress(96, 'switch')
                # Until the first epoch copy completes there is no cutover
                # witness: an interrupted regular enable can still retry from
                # the legacy writer. For a rebuild validate the existing cut
                # before touching even the inactive destination.
                if mode != 'off':
                    archive_count = _archive_cut(store)
                _transfer_epochs(root, source, _sql_epoch(root, store.incarnation))
                if mode == 'off':
                    if prepare is not None:
                        # A crash while writing the two enrollment witnesses
                        # still leaves an explicit, usable file reader.
                        replace_text(marker, 'legacy\n')
                    archive_count = _archive_cut(store, initial=True)
                replace_text(root / '.state' / 'forks.epoch', store.incarnation + '\n')
                if mode != 'rollback':
                    replace_text(marker, 'active\n')
                    if not os.fstat(lease.fileno()).st_size:
                        lease.write(b'enrolled\n')
                        lease.flush()
                        os.fsync(lease.fileno())
                    mode = 'active'
        else:
            raise ValueError('unknown maintenance action')
        result = {'mode': mode, 'verified': True}
        if migrating:
            result['dated'] = decisions
        if migrating or action in ('enable', 'rebuild'):
            result['archive_only'] = archive_count
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('enable', 'verify', 'rollback', 'rebuild', 'migrate-dated', 'migrate-preserving'))
    parser.add_argument('--offline', action='store_true', required=True,
                        help='confirm all writers including old code and mailbot are stopped')
    args = parser.parse_args(argv)
    print(json.dumps(maintain(args.action), sort_keys=True))


if __name__ == '__main__':
    # Use the same thread-local maintenance scope as forks_runtime.active().
    import forks_service
    forks_service.main()
