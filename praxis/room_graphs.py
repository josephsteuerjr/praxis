"""Volatile reverse dependencies for the ordinary room reader, POSIX only.

Never used for explicit evidence, publication, strict reads or the global proof
index. Only a strictly verified, unique suffix in the last evidence file can
retire existing presentation nodes without another batch proof. Any event
that could *create* a previously missing edge forces full evaluation.
"""
import logging
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock

import memory_provenance as proof
from room_revisions import MAX_ROOMS


class Miss(Exception):
    pass


def require(ok):
    if not ok:
        raise Miss


@dataclass(frozen=True)
class Cut:
    base: tuple
    last: tuple


def _cut(root):
    # Reuse the canonical signature, including tail bytes on recently changed
    # files. Enumerate with the proof reader so IO errors cannot imply absence.
    events, compacts, places = proof._publication_paths(root)
    require(events)
    files = events[:-1] + compacts + ([places] if places else [])
    base = tuple(proof._life_file_signature(path) for path in files)
    last = proof._life_file_signature(events[-1])
    require(last is not None and None not in base)
    return Cut(base, last)


@dataclass(frozen=True)
class Graph:
    root: Path
    place: str
    parsed: tuple
    cut: Cut
    prefix: tuple
    forbidden: set
    extra: frozenset
    edges: dict
    ranks: dict
    visible: frozenset
    covered: frozenset

    def advance(self, now):
        if now == self.cut:
            return self
        require(now.base == self.cut.base and self.cut.last[0] == now.last[0])
        require(now.last[1] > self.cut.last[1])
        day = Path(now.last[0])
        text = day.read_text("utf8")
        n, digest = self.prefix
        require(len(text) > n and text.endswith("\n"))
        checked = sha256(text[:n].encode())
        require(checked.digest() == digest)
        # Match _event_file_index's strict order, including universal newlines.
        lines = text[n:].splitlines()
        require(0 < len(lines) <= 256 and len(lines) + len(self.extra) <= 2048)
        seen = set(self.extra)
        lose = set()
        for line in lines:
            row = proof._json_object(line)
            require(row and proof._valid_event(row, day))
            eid = row["id"]
            require(eid not in self.forbidden and eid not in seen)
            seen.add(eid)
            info = proof._revision_rank(row)
            if info is not None:
                key, rank = info
                winner = self.ranks.get(key)
                if winner is not None and rank >= winner[0]:
                    lose.add(winner[1])
        # New ids cannot be referenced by ANY existing compact. A losing
        # source can only invalidate presentation, coverage stays unchanged.
        hidden = set()
        while lose:
            for parent in self.edges.get(lose.pop(), ()):
                if parent not in hidden:
                    hidden.add(parent)
                    lose.add(parent)
        checked.update(text[n:].encode())
        require(now == _cut(self.root))
        return replace(self, cut=now, prefix=(len(text), checked.digest()),
                       extra=frozenset(seen), visible=self.visible.difference(hidden))

    def project(self, parsed):
        # Always return the fresh local parser's objects and exact ordering.
        return ({k: v for k, v in parsed.items() if k in self.visible},
                {k: v for k, v in parsed.items() if k in self.covered})


_lock = Lock()
_cached = OrderedDict()


def _publish(key, old, result):
    # A slow freeze must not replace a competing, newer generation.
    with _lock:
        if _cached.get(key) is not old:
            return
        _cached.pop(key, None)
        if result is not None:
            _cached[key] = result
        while len(_cached) > MAX_ROOMS:
            _cached.popitem(last=False)


def _build(root, place, parsed, index, shown, covered):
    require(not index["duplicate_events"] and not index["duplicate_compacts"])
    require(shown.keys() <= covered.keys())
    cut = _cut(root)
    with proof._EVIDENCE_LOCK:
        slot = proof._EVIDENCE_CACHE.get(root.as_posix())
        require(slot and slot[1] is index and tuple(sorted((*cut.base, cut.last))) == slot[0])
        files = proof._EVIDENCE_FILE_CACHE[root.as_posix()]
        # Record even identities rejected as invalid by the strict parser.
        counts = []
        for stamp in (*cut.base, cut.last):
            if stamp[0].endswith(".jsonl"):
                cached_stamp, (file_counts, _) = files[stamp[0]]
                # A failed rebuild can leave the per-file cache ahead of the
                # last published whole index. Never mix those generations.
                require(stamp == cached_stamp and getattr(file_counts, "prefix", None))
                counts.append(file_counts)
        prefix = counts[-1].prefix
    forbidden = set()
    for c in counts:
        forbidden.update(c)
    for meta in index["compacts"].values():
        forbidden.update(meta["source_event_ids"])
    edges = defaultdict(list)
    ranks = {}
    for cid, (meta, _) in shown.items():
        for child in meta["source_compact_ids"]:
            edges[child].append(cid)
        for eid in meta["source_event_ids"]:
            edges[eid].append(cid)
            info = proof._revision_rank(index["events"][eid])
            if info is not None:
                key, rank = info
                require(key not in ranks or ranks[key][1] == eid)
                ranks[key] = rank, eid
    import memory_life as life
    original = tuple((cid, life._copy_compact_parse(item)) for cid, item in parsed.items())
    return Graph(root, place, original, cut, prefix, forbidden, frozenset(),
                 dict(edges), ranks, frozenset(shown), frozenset(covered))


_ERRORS = (Miss, OSError, ValueError, TypeError, RuntimeError, KeyError, OverflowError)


def resolve(root, place, parsed, filter_graph):
    root = root.resolve()
    key = root, place
    with _lock:
        old = _cached.get(key)
    if old is not None:
        try:
            require(tuple(parsed.items()) == old.parsed)
            now = _cut(root)
            try:
                fresh = old.advance(now)
            except Miss:
                # A parallel chat can append to the shared day during proof.
                # Retry once from the last proven prefix, never the torn read.
                if now.base != old.cut.base or now.last[0] != old.cut.last[0]:
                    raise
                later = _cut(root)
                require(later.base == now.base and later.last[0] == now.last[0]
                        and later.last[1] > now.last[1])
                fresh = old.advance(later)
        except _ERRORS:
            pass
        else:
            _publish(key, old, fresh)
            logging.getLogger("praxis-life").info(
                "room_graph hit appended=%d hidden=%d shown=%d coverage=%d",
                len(fresh.extra) - len(old.extra), len(old.visible) - len(fresh.visible),
                len(fresh.visible), len(fresh.covered))
            return fresh.project(parsed)
    evidence = proof.claim_evidence_index(root)
    shown = filter_graph(parsed, evidence, presentable=True)
    covered = filter_graph(parsed, evidence, presentable=False)
    if shown or covered:
        try:
            result = _build(root, place, parsed, evidence, shown, covered)
        except _ERRORS:
            result = None
        _publish(key, old, result)
    elif old is not None:
        _publish(key, old, None)
    return shown, covered
