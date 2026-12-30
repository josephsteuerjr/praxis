"""Explicit reading of selected past runs, separate from room recall.

The local operator supplies a trusted base, the owner's numeric Telegram ID and
reviewed pins (see `python -m forks_run_review --help`). Neither search nor a hit can
extend this selection. forks_navigation binds the tool to a private turn.
No frame injection, automatic crawl, cold fallback or write to RunManager.
Only pass a trusted local encoder, never a remote API.

    with RunRecall(base, [RunSelection(run_id, recap_sha)], owner_id='42') as r:
        hits = r.search('расхождение')
        if hits:
            evidence = r.open(hits[0]['address'], hits[0]['version'])

This reader is deliberately conservative: local files, closed runs only,
complete terminal journals, no mixed desk runs. Structural markers cannot detect
an unmarked paraphrase or copy: the selection must already be reviewed for use
in private. The body is a quote, not authority or proof of a current effect.
"""
from __future__ import annotations
import frame_language

import errno
import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from core.secrets import credential_floor
from forks_recall import EncoderError, Episode, Recall
from run_manager import EVENT_SCHEMA, RESULT_SCHEMA, SCHEMA, _strict_json_loads, _SAFE_ID, manifest_paths
from run_retention import read_evidence_bytes, safe_evidence_stream
from forks_io import discovery_directory as _discovery_directory


_SCOPE = 'runs:private'
_RUN_LOCK = threading.RLock()
_BODY_LIMIT = 256 * 1024
_WAL_LIMIT = 64 * 1024 * 1024
_DESK = re.compile(r'case-desk-[0-9a-f]{32}')
_SELECTION_LIMIT = 64
_SELECTION_BYTES = 65536
_UNAVAILABLE = (ValueError, OSError, KeyError, TypeError, RecursionError)


def _io_failure(exc):
    # Descriptor-safe reads wrap system errors in ContractError. Absence of
    # an archived member and structurally unsafe paths are not retry queues.
    cause = exc if isinstance(exc, OSError) else exc.__cause__
    return isinstance(cause, OSError) and cause.errno not in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR)


@dataclass(frozen=True)
class RunSelection:
    run_id: str
    sha256: str
    source: str = 'RECAP.md'
    version: str = ''  # v1 approvals were body-only; never silently upgrade those.
    review_id: str = ''  # a new review can restore a previously unavailable source

    def __post_init__(self):
        if (not re.fullmatch(r'[A-Za-z0-9_.-]+', self.run_id) or self.run_id in ('.', '..')
                or not re.fullmatch(r'[0-9a-f]{64}', self.sha256)
                or not re.fullmatch(r'(?:[0-9a-f]{64})?', self.version)
                or not re.fullmatch(r'(?:[0-9a-f]{32})?', self.review_id)
                or (self.review_id and not self.version)):
            raise ValueError('invalid run selection')
        if self.source != 'RECAP.md':
            match = re.fullmatch(r'result-([0-9]{4,12})', self.source)
            if not match or not int(match[1]) or self.source != f'result-{int(match[1]):04d}':
                raise ValueError('expected RECAP.md or canonical result ID')

    @property
    def address(self):
        return f'run:{self.run_id}:{self.source}'


def _require(condition):
    if not condition:
        raise ValueError('unavailable run evidence')


def _object(data):
    row = _strict_json_loads(data.decode('utf-8'))
    _require(isinstance(row, dict))
    return row


def _private_source(ctx, owner_id):
    if ctx.get('scope') != 'owner':
        return False
    origin, delivery = ctx['origin_chat_id'], ctx['delivery_chat_id']
    if ctx['kind'] == 'chat_turn':
        return origin == delivery == owner_id and ctx['principal_id'] in (owner_id, 'telegram:' + owner_id)
    return (ctx['kind'] in ('wake', 'task_window', 'coding_window')
            and ctx['principal_id'] == 'praxis:self' and origin is None and delivery is None)


def _ordinary(row):
    # R2 may mark only the model response, *after* the underlying ResultRef,
    # or its metadata on a second read. Never index a mixed run piecemeal.
    meta = row.get('metadata', {})
    _require(isinstance(meta, dict) and 'projection' not in meta and 'projection' not in row)
    _require(not _DESK.search(json.dumps(row, ensure_ascii=False)))
    # Earlier receipts can lack a label. Do not follow a cursor or take a
    # desk-capable hand as independent evidence of ordinary visibility.
    names = [row.get('name'), row.get('tool')]
    if 'call' in names and isinstance(row.get('args'), dict):
        names.append(row['args'].get('name'))
    for name in names:
        _require(name not in ('work', 'my_agenda', 'read_run_result', 'memory_navigate', 'memory_link', 'activity_sql'))


def _receipts(directory, run_id, manifest, fingerprint, observe=None):
    """Check to EOF once per run, even in inventory. Retain no inline content."""
    remaining = _WAL_LIMIT
    seq = 0
    refs = {}
    seen = set()
    terminal = None
    starts = {}
    with safe_evidence_stream(directory / 'events.jsonl') as events:
        before = os.fstat(events.fileno())
        while line := events.readline(remaining + 1):
            remaining -= len(line)
            _require(remaining >= 0 and line.endswith(b'\n'))
            fingerprint.update(line)
            row = _object(line)
            seq += 1
            _require(row['schema'] == EVENT_SCHEMA and row['run_id'] == run_id
                     and type(row['seq']) is int and row['seq'] == seq
                     and row['id'] == f'{run_id}:evt:{seq:08d}')
            _ordinary(row)
            kind = row['kind']
            if seq == 1 or kind == 'run_created':
                _require(seq == 1 and kind == 'run_created' and row['status'] == 'pending'
                         and row['context_snapshot'] == manifest['context_snapshot_ref'])
            if kind in ('resume_stale_reopened', 'resume_stale_closed', 'resume_stale_attention'):
                _require(terminal is None)
            if kind == 'status_changed':
                _require(terminal is None)
                if row['to_status'] in ('failed', 'done', 'cancelled'):
                    terminal = row
            if kind == 'tool_started':
                _require(row['call_id'] not in starts and terminal is None)
                starts[row['call_id']] = row['tool']
            if kind in ('recap_written', 'recap_recovered'):
                _require('RECAP.md' not in refs and terminal is not None and row['path'] == 'RECAP.md')
                recap = manifest['recap']
                _require(recap['status'] == 'written' and type(recap['size']) is int and type(row['size']) is int
                         and all(recap[k] == row[k] for k in ('path', 'size', 'sha256')))
                refs['RECAP.md'] = recap
            if 'result' in row:
                ref = row['result']
                _require(isinstance(ref, dict) and ref['schema'] == RESULT_SCHEMA
                         and ref['run_id'] == run_id and 'projection' not in ref)
                number = re.fullmatch(r'result-([0-9]{4,12})', ref['result_id'])
                _require(number and int(number[1]) not in seen and re.fullmatch(
                    r'results/' + number[1] + r'-[A-Za-z0-9_.-]+\.(?:log|bin)', ref['path']))
                seen.add(int(number[1]))
                # Model input, response, checkpoint and transport ResultRefs are
                # not tool evidence. Neither are legacy refs without a call ID.
                if (terminal is None and kind == 'tool_result' and ref.get('encoding') == 'utf-8'
                        and ref['path'].endswith('.log') and row.get('call_id')
                        and ref.get('call_id') == row['call_id'] and row['name'] == starts[row['call_id']]):
                    refs[ref['result_id']] = {k: ref[k] for k in ('path', 'size', 'sha256')}
            if observe is not None:
                # Private accumulator only. No publication before the complete
                # snapshot (including any later mixed-source marker) validates.
                observe(row)
    _require(type(manifest['event_seq']) is int and seq == manifest['event_seq']
             and terminal and terminal['to_status'] == manifest['status'] == manifest['terminal']['status']
             and terminal['at'] == manifest['terminal_at'])
    return refs, before


class _Evidence(NamedTuple):
    path: Path
    raw: bytes
    status: str
    digest: object
    refs: dict
    before: os.stat_result
    transport: tuple | None = None  # private Activity witness, distinct from readable refs


class AmbiguousManifest(ValueError):
    """The worker must distinguish a newly seen duplicate from an ineligible run."""


class MissingManifest(ValueError):
    """No manifest during lookup, even if a preceding inventory saw one."""


def _missing_member(exc):
    # safe_evidence_stream wraps openat errors. Only a missing final name
    # identifies a member; a lost ancestor invalidates membership itself.
    from run_retention import EvidenceNotFound
    if isinstance(exc, MissingManifest):
        return 'manifest.json'
    cause = exc if isinstance(exc, OSError) else exc.__cause__
    if isinstance(cause, FileNotFoundError):
        if isinstance(exc, EvidenceNotFound) and cause.filename and Path(cause.filename).name in ('events.jsonl', 'context.md'):
            return Path(cause.filename).name
        return 'manifest.json'
    return None


def _unique_manifest(root, run_id):
    # Unlike a best-effort glob or lexists, a failed probe of another bucket
    # cannot prove uniqueness or justify a permanent negative worker stamp.
    _require(_SAFE_ID.fullmatch(run_id) and run_id not in ('.', '..'))
    path = None
    with _discovery_directory(root) as directory, os.scandir(directory) as entries:
        for bucket in entries:
            if not bucket.is_dir(follow_symlinks=False):
                continue
            candidate = root / bucket.name / run_id / 'manifest.json'
            try:
                with _discovery_directory(candidate.parent) as fd:
                    if os.name == 'nt':
                        from forks_io import checked
                        checked(candidate)
                    else:
                        os.stat(candidate.name, dir_fd=fd, follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                # Match discovery: only real directories can contain a run.
                # A non-directory of the same name elsewhere is not a copy.
                continue
            if path is not None:
                raise AmbiguousManifest('duplicate run')
            path = candidate
    if path is None:
        raise MissingManifest('unavailable run evidence')
    # Preserve RunManager's discovery contract too: a second directory
    # alias is a duplicate for it, never another source to open here.
    if manifest_paths(root, run_id) != [path]:
        raise AmbiguousManifest('inconsistent run membership')
    return path


def _snapshot(base, run_id, owner_id, *, observe=None):
    # RunManager.manifest() may recover or promote files. This reader must
    # leave the snapshot alone, including on evidence gaps and failed checks.
    path = _unique_manifest(base / 'memory' / 'runs', run_id)
    raw = read_evidence_bytes(path, max_bytes=1024 * 1024)
    manifest = _object(raw)
    ctx = manifest['context']
    _require(manifest['schema'] == SCHEMA and manifest['status'] in ('done', 'failed')
             and isinstance(ctx, dict) and ctx['run_id'] == run_id
             and _private_source(ctx, owner_id))
    _ordinary(manifest)
    _ordinary(ctx)
    fingerprint = hashlib.sha256(raw)
    refs, before = _receipts(path.parent, run_id, manifest, fingerprint, observe)
    return _Evidence(path, raw, manifest['status'], fingerprint, refs, before)


def _stable(snapshot):
    path, before = snapshot.path, snapshot.before
    # A close does not make a run directory immutable. Reject concurrent
    # publication observed while reading this version, including a new WAL head.
    if _unique_manifest(path.parents[2], path.parent.name) != path:
        raise AmbiguousManifest('run changed buckets')
    _require(read_evidence_bytes(path, max_bytes=1024 * 1024) == snapshot.raw)
    with safe_evidence_stream(path.with_name('events.jsonl')) as stream:
        after = os.fstat(stream.fileno())
        _require(os.path.samestat(before, after) and before.st_size == after.st_size
                 and before.st_ctime_ns == after.st_ctime_ns and before.st_mtime_ns == after.st_mtime_ns)


def _checked(snapshot, choice):
    path, status, digest, refs = snapshot.path, snapshot.status, snapshot.digest, snapshot.refs
    ref = refs[choice.source]
    _require(ref['sha256'] == choice.sha256 and type(ref['size']) is int and 0 < ref['size'] <= _BODY_LIMIT)
    body = read_evidence_bytes(path.parent / ref['path'], max_bytes=_BODY_LIMIT)
    _require(len(body) == ref['size'] and hashlib.sha256(body).hexdigest() == choice.sha256)
    _stable(snapshot)
    text = body.decode('utf-8')
    _require(text.strip() and '\0' not in text and not _DESK.search(text)
             and not credential_floor(choice.address, text))
    fingerprint = digest.copy()
    fingerprint.update(b'\0' + choice.address.encode() + b'\0' + body)
    version = fingerprint.hexdigest()
    _require(not choice.version or version == choice.version)
    return dict(address=choice.address, version=version, sha256=choice.sha256,
                notice=frame_language.text('life.run_notice'), status_at_close=status, quote=text)


def _read(base, choice, owner_id):
    return _checked(_snapshot(base, choice.run_id, owner_id), choice)


class RunRecall:
    """Rebuild on entry. rejected contains only zero-based selection positions.

    Search returns short quotes; open returns the exact UTF-8 source in quote.
    Neither returns text from SQLite. Missing or revised evidence cannot be
    opened through an earlier hit. Nothing is shared with ordinary hints.
    """
    def __init__(self, base, selections, *, owner_id: str, encode=None, model=''):
        if not re.fullmatch(r'[1-9][0-9]*', owner_id):
            raise ValueError('expected numeric owner ID')
        self._base = Path(base).absolute()
        self._owner = owner_id
        self._args = dict(encode=encode, model=model)
        self._choices = self._validate(selections)
        self.rejected = set()
        self._index = None

    @staticmethod
    def _validate(selections):
        choices = {}
        for i, selection in enumerate(selections):
            if not isinstance(selection, RunSelection) or selection.address in choices:
                raise ValueError('expected distinct run selections')
            choices[selection.address] = (i, selection)
        return choices

    def _source(self, address):
        i, choice = self._choices[address]
        try:
            return _read(self._base, choice, self._owner)
        except _UNAVAILABLE:
            self.rejected.add(i)
            return None

    def _episodes(self, addresses):
        grouped = {}
        for address in addresses:
            index, choice = self._choices[address]
            grouped.setdefault(choice.run_id, []).append((index, choice))
        for run_id, choices in grouped.items():
            try:
                snapshot = _snapshot(self._base, run_id, self._owner)
            except _UNAVAILABLE:
                self.rejected.update(i for i, _ in choices)
                continue
            for i, choice in choices:
                try:
                    source = _checked(snapshot, choice)
                except _UNAVAILABLE:
                    self.rejected.add(i)
                    continue
                yield Episode(choice.address, source['version'], source['quote'], _SCOPE)

    def _put(self, index, addresses):
        # Preserve eager private indexing when available. A failed native
        # batch rolls back; retain the exact reviewed delta for lexical reads
        # and let a future vector query retry, without reopening neighbours.
        episodes = list(self._episodes(addresses))
        try:
            index.put_many(episodes)
        except EncoderError:
            index.put_many(episodes, defer_vectors=True)

    def __enter__(self):
        if os.name not in ('nt', 'posix'):
            raise RuntimeError('run evidence requires local checked reads')
        if self._index is not None:
            raise RuntimeError('already open')
        self.rejected.clear()
        index = Recall(':memory:', **self._args)
        try:
            self._put(index, self._choices)
        except BaseException:
            index.close()
            raise
        self._index = index
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        index, self._index = self._index, None
        if index is not None:
            index.close()

    def refresh(self, selections):
        """Replace permission for one address without re-encoding its neighbours.

        Sources must be closed before being selected. A rejected source must
        be reviewed again (or reopened after process restart).
        """
        choices = self._validate(selections)
        unchanged = {key for key, (_, item) in choices.items()
                     if key in self._choices and item == self._choices[key][1]}
        for key in self._choices.keys() - unchanged:
            self._index.delete(key, visibility=_SCOPE)
        self.rejected = {choices[key][0] for key in unchanged
                         if self._choices[key][0] in self.rejected}
        self._choices = choices
        if len(choices) != len(unchanged):
            self._put(self._index, (key for key in choices if key not in unchanged))

    def open(self, address, version):
        if self._index is None:
            raise RuntimeError('use with RunRecall(...)')
        if (address not in self._choices or self._choices[address][0] in self.rejected
                or not self._index.get(address, version, visibility=_SCOPE)):
            return None
        source = self._source(address)
        if not source or source['version'] != version:
            self.rejected.add(self._choices[address][0])
            self._index.delete(address, visibility=_SCOPE, version=version)
            return None
        return source

    def search(self, query, *, limit=10, mode='hybrid'):
        if self._index is None:
            raise RuntimeError('use with RunRecall(...)')
        return self._verified(self._index.search(query, visibility=_SCOPE, mode=mode, limit=limit))

    def similar(self, address, version, *, limit=10):
        if not self.open(address, version):
            return []
        return self._verified(self._index.similar(address, version, visibility=_SCOPE, limit=limit))

    def _verified(self, candidates):
        hits = []
        for candidate in candidates:
            if source := self.open(candidate['address'], candidate['version']):
                text = source.pop('quote')
                hits.append(dict(source, excerpt=text[:400], truncated=len(text) > 400))
        return hits


def _selection(root, owner_id):
    # Separate, explicit, operator-reviewed pins. Never read from the model's
    # arguments or learn a candidate by walking the runs tree. Missing means off.
    from run_retention import EvidenceNotFound
    try:
        raw = read_evidence_bytes(root / '.state' / 'forks-runs.json', max_bytes=_SELECTION_BYTES)
    except EvidenceNotFound:
        return ()
    obj = _object(raw)
    _require(set(obj) == {'schema', 'owner_id', 'sources'}
             and obj['schema'] in ('praxis.forks.runs.v1', 'praxis.forks.runs.v2') and obj['owner_id'] == owner_id
             and isinstance(obj['sources'], list) and len(obj['sources']) <= _SELECTION_LIMIT)
    if obj['schema'] == 'praxis.forks.runs.v2':
        _require(all('version' in row and 'source' in row and 'review_id' in row
                     and bool(row['version']) == bool(row['review_id']) for row in obj['sources']))
    choices = tuple(RunSelection(**row) for row in obj['sources'])
    if obj['schema'] == 'praxis.forks.runs.v1':
        _require(not any(c.version or c.review_id for c in choices))
    RunRecall._validate(choices)
    return choices


def navigate(store, owner_id, *, action, query='', address='', version='', mode='hybrid', limit=5):
    """Private, model-initiated navigation only. Serialized separately from Life."""
    with _RUN_LOCK:
        sources = _selection(store.root, owner_id)
        reader = getattr(store, '_run_recall', None)
        if reader is not None and (not sources or reader._owner != owner_id):
            reader.close()
            store._run_recall = reader = None
        if not sources:
            return [], 'no_selected_runs'
        # A point read must not require the search accelerator or re-open any
        # other journal, even when this process has not searched before.
        if action == 'open':
            direct = RunRecall(store.root.parent, sources, owner_id=owner_id)
            item = direct._source(address) if address in direct._choices else None
            rows = [item] if item and item['version'] == version else []
            _require(sources == _selection(store.root, owner_id))
            return rows, ''
        if reader is None:
            recall = getattr(store, 'recall', None)
            reader = RunRecall(store.root.parent, sources, owner_id=owner_id,
                               encode=getattr(recall, 'encode', None), model=getattr(recall, 'model', ''))
            store._run_recall = reader.__enter__()
            store._stack.callback(reader.close)
        else:
            try:
                reader.refresh(sources)
            except BaseException:
                reader.close()
                store._run_recall = None
                raise
        if action == 'similar':
            rows = reader.similar(address, version, limit=limit)
        elif action == 'search':
            rows = reader.search(query, mode=mode, limit=limit)
        else:
            raise ValueError('unsupported run action')
        _require(sources == _selection(store.root, owner_id))
        return rows, 'some_selected_runs_unavailable' if reader.rejected else ''
