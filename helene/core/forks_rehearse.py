"""Rehearse Life cutover, rollback and re-entry on a disposable local copy.

python -B -m forks_rehearse --offline --synthetic
python -B -m forks_rehearse --offline --copy /private/legacy-snapshot

Supply an already frozen, isolated base containing memory/, never a running tree.
Only migration inputs are copied to a private temporary directory. No credentials,
soul, run bodies, network, runner, model or existing SQL are required. This proves
parity with this code's legacy reader, not a deployment or an older binary.
"""
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import fnmatch
import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
import forks_io


class CopyChanged(RuntimeError):
    pass


class UnsafeInput(ValueError):
    pass


class OriginalsChanged(RuntimeError):
    pass


class EmptyCorpus(ValueError):
    pass


# Do not copy arbitrary .state, indexes, keys, run records or the installation.
_ORIGINALS = ('life/events/*.jsonl', 'life/compacts/*/*.md', 'life/places.json',
              'life/archive-repair/*/*.json', 'life/archive-repair/*/*.md',
              'groups/*/archive.jsonl', '.state/group_context/*.route.json',
              '.state/group_wakes.json', '.state/forks-selection.jsonl')
_DERIVED = ('.buffers/*.json', '.state/life/*.json', '.state/life/*.dirty',
            '.state/epoch/*.json', '.state/group_context/*.json', 'groups/*/MAP.md')


def _paths(root, patterns):
    # Path.glob can swallow errors and traverse symlinked directory components.
    def walk(directory, parts):
        for entry in directory.iterdir():
            if not fnmatch.fnmatchcase(entry.name, parts[0]):
                continue
            try:
                mode = forks_io.checked(entry).st_mode
            except OSError as exc:
                raise UnsafeInput from exc
            if len(parts) > 1:
                if stat.S_ISDIR(mode):
                    yield from walk(entry, parts[1:])
                elif not stat.S_ISREG(mode):
                    raise UnsafeInput
            elif stat.S_ISREG(mode):
                yield entry.relative_to(root)
            else:
                raise UnsafeInput
    if not stat.S_ISDIR(forks_io.checked(root).st_mode):
        raise UnsafeInput
    return sorted({p for pattern in patterns for p in walk(root, pattern.split('/'))
                   if not (p.parent == Path('.state/life') and '.' in p.stem)})


def _manifest(root, patterns=_ORIGINALS, destination=None):
    manifest = {}
    for rel in _paths(root, patterns):
        digest = hashlib.sha256()
        path = root / rel
        with contextlib.ExitStack() as stack:
            stream = stack.enter_context(forks_io.offline_input(root, rel))
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise UnsafeInput
            if destination:
                target = destination / rel
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                out = stack.enter_context(target.open('xb'))
            size = 0
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
                if destination:
                    out.write(chunk)
            after = forks_io.checked(path)
            if (not forks_io._unchanged(before, after)
                    or (os.name == 'posix' and before.st_ctime_ns != after.st_ctime_ns)
                    or size != before.st_size):
                raise CopyChanged
            manifest[rel] = (size, digest.digest())
    return manifest


def _copy(base, target):
    import forks_service as svc
    root = base.resolve(strict=True) / 'memory'
    if (root == Path(__file__).resolve().parent / 'memory' or root in target.resolve().parents
            or root.is_symlink() or (root / '.state').is_symlink()
            or root.resolve() != root or (root / '.state').resolve() != root / '.state'):
        raise UnsafeInput
    for name in ('forks.mode', 'forks.service'):
        if (root / '.state' / name).is_symlink():
            raise UnsafeInput
    if svc._mode(root) not in ('off', 'legacy'):
        raise UnsafeInput
    patterns = _ORIGINALS + _DERIVED
    captured = _manifest(root, patterns, target)
    if captured != _manifest(root, patterns) or captured != _manifest(target, patterns):
        raise CopyChanged


def _digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).digest()


def _hot(rows):
    # Same public shape as hot_records, derived from legacy reconstruction,
    # not a stale disk mirror (a torn-down legacy writer may leave one dirty).
    import memory_life as ml
    for row in rows:
        actor = (row['actor'] or row['line'].split(':', 1)[0]).strip()
        direction = row['direction']
        if direction not in ('in', 'out'):
            direction = 'out' if actor.casefold() == 'praxis' else 'in'
        yield dict(id=row['id'], line=row['line'], actor=actor, direction=direction,
                   ts=ml._epoch(row['ts']), source_id=row['source_id'], meta=row.get('meta') or {})


def _inventory(root, counts):
    import forks_service as svc
    import memory_life as ml
    from forks_runtime import unique
    counts['cursors'] = sum(ml.is_state_file(p) for p in svc._files(ml.STATE_DIR))
    for path in svc._files(root / '.buffers'):
        lines = json.loads(path.read_bytes(), object_pairs_hook=unique)
        if not isinstance(lines, list):
            raise UnsafeInput
        if ml.place_key(path.stem) != path.stem:
            counts['absorbed_buffers'] += 1
        elif ml._load_state(path.stem).get('bootstrap_v1'):
            counts['bootstrapped_buffers'] += 1
        else:
            counts['unmigrated_buffers' if lines else 'unmigrated_empty_buffers'] += 1
    for rel in _paths(root, ('life/compacts/*/*.md',)):
        meta = ml.read_artifact_meta(root / rel)
        counts['legacy_compacts' if meta.get('legacy') else 'compacts'] += 1
    for rel in _paths(root, ('life/events/*.jsonl', 'groups/*/archive.jsonl',
                             '.state/forks-selection.jsonl')):
        kind = {'life': 'events', 'groups': 'archive_rows', '.state': 'selection_rows'}[rel.parts[0]]
        with (root / rel).open('rb') as src:
            counts[kind] += sum(1 for _ in src)
    if not counts['events']:
        raise EmptyCorpus


def _legacy_cut(root, counts):
    import forks_service as svc
    import memory_life as ml
    import memory_provenance as proof
    evidence, groups = svc._legacy_inputs(root)
    # The legacy tape resolves by place and (ts,id). Reconstruct the independent
    # canonical peer-wide election from physical journal order as well. Compare
    # SQL with that oracle, and report every old-reader incompatibility separately.
    winners = set()
    ordered = []
    for day in proof._publication_paths(root)[0]:
        with day.open('rb') as stream:
            for line in stream:
                row = json.loads(line)
                if row['kind'] == 'conversation_message':
                    ordered.append(evidence['events'].get(row['id'], row))
    winners.update(r['id'] for r in proof.current_conversation_events(ordered))
    del ordered
    places = set(groups) | {ml.place_key(m['chat_id']) for m in evidence['compacts'].values()}
    for path in svc._files(ml.STATE_DIR):
        if ml.is_state_file(path):
            places.add(ml.place_key(json.loads(path.read_bytes())['chat_id']))
    cuts = {}
    for place in sorted(places):
        with ml._state_write_guard(place):
            rows = groups.pop(place, [])
            state = ml._rebuild_state_locked(place, evidence=evidence, persist=False, messages=rows)
            shown, coverage, _ = ml._both_graphs(place, evidence=evidence)
            legacy = sorted(r['id'] for r in proof.current_conversation_events(rows))
            current = sorted(r['id'] for r in rows if r['id'] in winners)
            if current != legacy:
                counts['legacy_revision_places'] += 1
                counts['legacy_only_ids'] += len(set(legacy)-set(current))
                counts['canonical_only_ids'] += len(set(current)-set(legacy))
            covered = sorted({eid for meta, _ in coverage.values() for eid in meta['source_event_ids']})
            hot = list(_hot(state['hot']))
            if hot != ml.hot_records(place):
                counts['input_cursor_drift'] += 1
            if current != legacy:
                keep = set(current) - set(covered)
                expected = list(_hot(ml._conversation_hot_rows(r for r in rows if r['id'] in keep)))
                if expected != hot:
                    counts['legacy_hot_drift'] += 1
                hot = expected
            counts.update(messages=len(rows), current=len(current), covered=len(covered),
                          hot=len(hot), frontier=len(state['frontier']), presentable=len(shown))
            cuts[place] = dict(hot=_digest(hot), current=_digest(current), covered=_digest(covered),
                               admitted=_digest(sorted(coverage)), shown=_digest(sorted(shown)),
                               frontier=_digest(sorted(m['id'] for m in state['frontier'])),
                               summary=_digest(ml.render_context_summary(shown)))
    counts['places'] = len(cuts)
    if not counts['messages']:
        raise EmptyCorpus
    return cuts


def _epochs(directory):
    import forks_service as svc
    saved = {}
    for path in svc._files(directory):
        item = json.loads(path.read_bytes())
        fields = {k: item[k] for k in ('pending', 'pending_id', 'dossier_accumulator') if k in item}
        fields['n'] = max(int(item.get('n') or 0), int((item.get('tape') or {}).get('n') or 0))
        saved[path.name] = _digest(fields)
    return saved


def _check_active(root, cuts, epochs, counts, errors):
    import forks_service as svc
    import memory_life as ml
    with svc.service() as store:
        if store is None:
            raise RuntimeError('inactive')
        db = store.db
        counts['archive_only'] = db.execute('SELECT count(*) FROM fold_legacy').fetchone()[0]
        counts['verified_folds'] = db.execute('SELECT count(*) FROM fold').fetchone()[0]
        counts['history_indexed'] = db.execute('SELECT count(*) FROM history_item').fetchone()[0]
        if counts['archive_only'] + counts['verified_folds'] != counts['compacts'] + counts['legacy_compacts']:
            errors['compact_inventory'] += 1
        if _epochs(svc._active_epoch(root, store)) != epochs:
            errors['epoch_transfer'] += 1
        for key, table in [('events', 'ev'), ('archive_rows', 'archive_receipt')]:
            if counts[key] != db.execute('SELECT count(*) FROM ' + table).fetchone()[0]:
                errors[key] += 1
        counts['pending_revisions'] = db.execute('SELECT count(*) FROM archive_receipt '
                                                  'WHERE pending=1 AND revision=1').fetchone()[0]
        # One partitioned scan, not one full scan per place. These are offline
        # checks of the entire projection, not a pattern for serving a frame.
        from collections import defaultdict
        actual = defaultdict(lambda: {'current': [], 'covered': []})
        for place, eid, current, covered in db.execute('SELECT place,id,current,covered FROM ev '
                                                       'WHERE place IS NOT NULL ORDER BY id'):
            if place not in cuts:
                errors['unknown_place'] += 1
            if current:
                actual[place]['current'].append(eid)
            if covered:
                actual[place]['covered'].append(eid)
        for place, expected in cuts.items():
            observed = actual.pop(place, {'current': [], 'covered': []})
            nodes = db.execute('SELECT id,presentable FROM fold WHERE place=? ORDER BY id', (place,)).fetchall()
            observed.update(admitted=[cid for cid,_ in nodes], shown=[cid for cid,ok in nodes if ok])
            observed.update(hot=ml.hot_records(place), summary=ml.context_summary(place),
                            frontier=sorted(r[0] for r in db.execute('SELECT id FROM fold WHERE place=? '
                                'AND presentable=1 AND shown_parents=0', (place,))))
            for key, digest in expected.items():
                if _digest(observed[key]) != digest:
                    errors['projection_' + key] += 1
    counts['active_checks'] += 1


def _check_rollback(root, cuts, epochs, errors):
    import forks_service as svc
    import memory_life as ml
    with svc.service() as store:
        if store is not None:
            raise RuntimeError('not legacy')
        if _epochs(root / '.state' / 'epoch') != epochs:
            errors['legacy_epochs'] += 1
        mirrors = svc._buffers(root)
        for place, expected in cuts.items():
            hot = ml.hot_records(place)
            state = ml._load_state(place)
            if _digest(hot) != expected['hot']:
                errors['legacy_hot'] += 1
            if _digest(sorted(m['id'] for m in state['frontier'])) != expected['frontier']:
                errors['legacy_frontier'] += 1
            for path in mirrors.get(place, ()):
                if (not state.get('bootstrap_v1') or path.stem != place
                        or json.loads(path.read_bytes()) != [r['line'] for r in hot]):
                    errors['legacy_mirror'] += 1


def _cycle(root, counts, errors):
    import forks_service as svc
    import memory_life as ml
    if root != ml.MEM_DIR or svc._mode(root) != 'off':
        raise UnsafeInput
    original = _manifest(root)
    counts['original_files'] = len(original)
    _inventory(root, counts)
    epochs = _epochs(root / '.state' / 'epoch')
    with svc.service():
        cuts = _legacy_cut(root, counts)
    for step in ('enable', 'verify', 'rollback', 'enable', 'verify'):
        try:
            svc.maintain(step)
        except svc.IncompatibleCut as exc:
            counts.update({'preflight_' + key: value for key, value in exc.counts.items()})
            if original != _manifest(root):
                raise OriginalsChanged from exc
            raise
        counts[step] += 1
        if step == 'verify':
            _check_active(root, cuts, epochs, counts, errors)
        elif step == 'rollback':
            _check_rollback(root, cuts, epochs, errors)
            counts['legacy_checks'] += 1
        if step != 'enable' and original != _manifest(root):
            raise OriginalsChanged


def _seed(root):
    import group_context as gc
    import memory_life as ml
    if (not root.is_absolute() or root != ml.MEM_DIR or root != gc.MEM_DIR
            or root.resolve() == Path(__file__).resolve().parent / 'memory'
            or (root.exists() and any(root.iterdir()))):
        raise UnsafeInput
    room, other, alias = '-111', '-222', '-111__topic__5'
    ml.bind_place(room, [alias])
    ml.bootstrap_legacy(room, ['A: earlier'], summary='Original source-free note', last_ts=1)
    def message(chat, key, text, ts):
        return ml.record_message(chat, 'A: ' + text, actor='A', direction='in', source_id=key,
                                 dedupe_key=f'telegram:{chat}:{key}:in', ts=ts)
    def fold(row):
        ml._write_compact(room, {'summary': 'Synthetic recap', 'open_threads': [], 'claims': [],
                                'episodes': []}, tier=1, depth=1, source_events=[row['id']],
                          source_compacts=[], event_count=1, continued=False,
                          first_ts=row['ts'], last_ts=row['ts'])
    fold(message(room, '1', 'old', 2))
    fold(message(alias, '2', 'still valid', 3))
    message(room, '1:edit:1', 'changed', 4)
    message(room, '3', 'removed', 5)
    message(room, '3:delete', 'tombstone', 6)
    message(other, '1', 'different peer', 7)
    message('101', '1', 'DM', 8)
    ml.append_event('mail_received', text='Synthetic receipt', ts=9)
    gc.observe_message(peer_id=other, topic_id=None, message_id=1, sender_id=42,
                       sender_name='A', reply_to_message_id=None, timestamp=7,
                       text='different peer', origin='live')
    for name, value in [('.buffers/' + room + '.json', ['A: stale mirror']),
                        ('.buffers/' + alias + '.json', ['A: stale alias']),
                        ('.state/epoch/' + room + '.json', {'n': 2, 'pending': 'next', 'tape': {'n': 3}})]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf8')


def _run(args, counts, errors):
    if os.name not in ('nt', 'posix') or 'memory_life' in sys.modules:
        raise UnsafeInput  # PRAXIS_BASE is captured on import: fresh process only.
    os.umask(0o077)
    logging.disable(sys.maxsize)
    with tempfile.TemporaryDirectory(prefix='forks-check-') as tmp:
        base = Path(tmp).resolve()
        root = base / 'memory'
        root.mkdir(mode=0o700)
        os.environ['PRAXIS_BASE'] = str(base)
        os.environ['PRAXIS_VERIFIED_DAYS'] = '0'
        os.environ.pop('PRAXIS_FORKS_MINILM_DIR', None)
        if args.copy:
            _copy(args.copy, root)
        else:
            _seed(root)
        _cycle(root, counts, errors)


def _failure(exc):
    # Distinguish operationally different refusals, never print arbitrary text.
    for prefix, kind in (
        ('finish legacy buffer', 'IncompleteBootstrap'), ('drain pending group', 'PendingWakes'),
        ('reconcile unjoined archive', 'PendingArchiveRevisions'),
        ('legacy hot state', 'LegacyRevisionConflict'), ('legacy frontier', 'LegacyFrontierConflict'),
        ('unreconciled bytes', 'CursorResidual'), ('invalid state', 'MalformedCursor'),
        ('forks: malformed Life event', 'InvalidLifeEvent'),
        ('forks: duplicate Life event', 'DuplicateLifeEvent'),
        ('forks: conflicting Life', 'RevisionTie'), ('ambiguous Life row', 'AmbiguousLifeRow'),
        ('forks: unproved compact', 'UnprovedCompact'),
        ('forks: invalid canonical compact', 'MalformedCompact'),
        ('forks: missing recap', 'InconsistentRecap'),
        ('invalid or incomplete group archive', 'MalformedArchive'),
    ):
        if str(exc).startswith(prefix):
            return kind
    return type(exc).__name__


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline', required=True, action='store_true')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--copy', type=Path, metavar='LEGACY_BASE')
    mode.add_argument('--synthetic', action='store_true')
    args = parser.parse_args(argv)
    counts, errors = Counter(), Counter()
    # Never relay an exception message, filename, digest, chat key or log line.
    with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            _run(args, counts, errors)
        except Exception as exc:
            kind = _failure(exc)
            errors[kind] += 1
            if kind in ('RuntimeError','ValueError','KeyError','TypeError','IndexError','OperationalError','IntegrityError'):
                import traceback
                for frame in traceback.extract_tb(exc.__traceback__)[-4:]:
                    if Path(frame.filename).stem.startswith('forks_'):
                        errors['site_' + frame.name.lstrip('_')] = frame.lineno
    print(json.dumps({'counts': counts, 'errors': errors}, sort_keys=True))
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
