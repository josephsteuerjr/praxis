"""Derived presentation index. Canonical readers still own proof and coverage.

Only called under the existing exact-place write guard. Published generations
are never modified. The frame reader can finish a cut after releasing the guard.
"""
from bisect import bisect_right, insort
from collections import OrderedDict
from copy import copy
from math import isfinite
from threading import Lock
from time import perf_counter
from types import MappingProxyType
from weakref import ref

import memory_provenance as provenance


class Miss(Exception):
    """Cannot prove that an incremental read is equivalent to iter_events."""


class IncompleteDay(Miss):
    """Do not issue a reusable revision proof after even one uncertain read."""


# Bound both retention and cross-room contention. The lock protects only LRU
# operations, never disk access, route reads, graph queries or the state guard.
_slots = OrderedDict()
_lock = Lock()
# Leave room for smaller conversations beside two active large places.
# Share the slot count with room_graphs. The total row ceiling is unchanged.
MAX_ROOMS = 4
_MAX_ROWS = 150_000


def _order(row):
    import memory_life as life
    ts = row.get("ts")
    if not isinstance(ts, str) or not ts.endswith("Z"):
        raise Miss  # locale-dependent ordering must be re-evaluated
    value = life._epoch(ts)
    if not isfinite(value):
        raise Miss
    return value, row["id"]


class Room:
    def __init__(self, peer):
        self.peer = peer
        self.by_id = {}
        self.winners = {}
        self.current = set()
        self.recent = []
        self.telegram = []
        self.exact = {}
        self.revisions = {}
        self.lineage = {}
        self.deleted = set()

    def extend(self, incoming, *, building=False):
        """Construct the next generation privately, including losing revisions."""
        import memory_life as life
        result = self
        if not building:
            result = copy(self)
            if not incoming:
                return result
            for name in ("by_id", "winners", "current", "recent", "telegram",
                         "exact", "revisions", "lineage", "deleted"):
                setattr(result, name, getattr(self, name).copy())
        out = []
        collect = life._epoch_telegram_collector(self.peer, out)
        def index(table, key, eid):
            # Immutable buckets. For an out-of-order append re-sort ONLY this key.
            bucket = table.get(key, ())
            table[key] = (eid,) if not bucket else tuple(sorted(
                (*bucket, eid), key=lambda i: _order(result.by_id[i])))

        for row in incoming:
            eid = row.get("id")
            if not isinstance(eid, str) or not eid or eid in result.by_id:
                raise Miss
            order = _order(row)
            result.by_id[eid] = row
            if row.get("dedupe_key"):
                if building:
                    result.recent.append(order)
                else:
                    insort(result.recent, order)
            info = provenance._revision_rank(row)
            if info is None:
                result.current.add(eid)
                continue
            key, rank = info
            if any(isinstance(v, float) and not isfinite(v) for v in rank):
                raise Miss
            if key[0] == self.peer:
                # The exact signature is shared with the historical tape reader.
                collect(row, key, bool(rank[0]))
                item = out.pop()
                if building:
                    result.telegram.append(item)
                else:
                    position = bisect_right(result.telegram, order,
                                            key=lambda x: _order(result.by_id[x[1]]))
                    result.telegram.insert(position, item)
                signature = item[2]
                index(result.exact, signature, eid)
                if ":edit:" in signature[0] or signature[0].endswith(":delete"):
                    index(result.revisions, signature[:2], eid)
            # iter_events breaks equal ranks by (timestamp, id). Distinct ids
            # make this total. Strict evidence separately uses file/line order.
            candidate = rank, order
            previous = result.winners.get(key)
            if previous is not None:
                if candidate < previous:
                    continue
                result.current.remove(previous[1][1])
            result.winners[key] = candidate
            result.current.add(eid)
            if key[0] == self.peer:
                mid = key[1]
                result.lineage[mid] = (eid,)
                if rank[0]:
                    result.deleted.add(mid)
                else:
                    result.deleted.discard(mid)
        result.recent = result.recent[-400:]
        return result

    def uncovered(self, covered):
        rows = (self.by_id[eid] for eid in self.current.difference(covered))
        return sorted(rows, key=_order)

    def dedupe(self):
        return [{"key": self.by_id[eid]["dedupe_key"], "id": eid}
                for _, eid in self.recent]

    def joins(self):
        return (MappingProxyType(self.exact), MappingProxyType(self.revisions),
                MappingProxyType(self.lineage), self.deleted.copy())


def _advance(old, place, capture):
    import memory_life as life
    paths = life._event_paths(strict=True)
    # A new day is just another suffix. A missing or inserted historical
    # file still requires the full reader.
    if paths[:len(old.days)] != list(old.days):
        raise Miss("paths")
    bound, resolve = life._place_read_resolver()
    def belongs(key):
        return (provenance.same_conversation(key, place, bound)
                or resolve(key) == resolve(place))
    # Includes keys which used to be outside this place.
    membership = old.membership.copy()
    if any(hit != belongs(key) for key, hit in membership.items()):
        raise Miss("membership")
    delta = []
    days = {}
    refs = {}
    for path in paths:
        day = life._event_file_records(path)
        if not isinstance(day, life._EventDay):
            raise IncompleteDay
        token, n = old.days.get(path, (day._generation, 0))
        if day._generation is not token or len(day) < n:
            raise Miss("generation")
        refs[path] = ref(day)
        days[path] = (token, len(day))
        for row in day[n:]:
            if row.get("kind") != "conversation_message":
                continue
            key = str(row.get("chat_id"))
            if key not in membership:
                membership[key] = belongs(key)
            if membership[key]:
                delta.append(life._event_copy(row))
    result = old.extend(delta)
    life.log.info("room_revisions hit ranked=%d rows=%d", len(delta), len(result.by_id))
    result.days, result.membership = days, membership
    if capture is not None:
        capture.days, capture.membership = refs, membership.copy()
    return result


def _build(place, peer, capture):
    import memory_life as life
    proof = capture or life._RevisionProjection(None, place, None, None)
    messages = life.iter_events(chat_id=place, kinds={"conversation_message"}, _capture=proof)
    if (not messages or len(messages) > _MAX_ROWS or proof.membership is None
            or not proof._same_days(place)):
        proof.membership = None
        return None, messages
    try:
        result = Room(peer).extend(messages, building=True)
        result.membership = proof.membership.copy()
        result.days = {}
        for path, weak in proof.days.items():
            day = weak()
            if day is None:
                raise Miss
            result.days[path] = (day._generation, len(day))
        return result, None
    except Miss:
        return None, messages


def read(place, peer, capture=None):
    """Return (derived view, None) or (None, ordinary ordered messages)."""
    import memory_life as life
    if not life.events_cache_enabled():
        return None, life.iter_events(chat_id=place, kinds={"conversation_message"},
                                     **({"_capture": capture} if capture is not None else {}))
    key = str(life.EVENTS_DIR), place, str(peer)
    with _lock:
        old = _slots.get(key)
    uncertain = False
    reason = "cold"
    if old is not None:
        try:
            result = _advance(old, place, capture)
        except (IncompleteDay, OSError, ValueError, RuntimeError):
            result = None
            uncertain = True
            reason = "uncertain"
        except Miss as miss:
            reason = miss.args[0] if miss.args else "row"
            result = None
    else:
        result = None
    messages = None
    if result is None:
        start = perf_counter()
        result, messages = _build(place, str(peer), capture)
        life.log.info("room_revisions build reason=%s rows=%d indexed=%s ms=%.3f",
                      reason, len(result.by_id) if result is not None else len(messages),
                      result is not None, (perf_counter() - start) * 1000)
    if uncertain and capture is not None:
        # A retry may have produced a complete view, but the caller must
        # independently re-materialise after an incomplete source read.
        capture.membership = None
    with _lock:
        _slots.pop(key, None)
        if result is not None and len(result.by_id) <= _MAX_ROWS:
            _slots[key] = result
            while len(_slots) > MAX_ROOMS or sum(len(v.by_id) for v in _slots.values()) > _MAX_ROWS:
                _slots.popitem(last=False)
    return result, messages
