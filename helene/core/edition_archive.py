"""Edition flat Telegram archives constrain current life evidence, including old indexes."""
import json
import re
from functools import lru_cache


def _decode(lines):
    """Only immutable mirror facts. Peer, current candidates and DM policy are caller state."""
    for raw in lines:
        if not raw.strip():
            continue
        row = json.loads(raw)
        if not isinstance(row, dict):
            raise ValueError()
        native = str(row.get("source_message_id") or "")
        if row.get("source") == "botapi" and native.isdecimal():
            yield (str(row.get("telegram_account") or "legacy"), int(native),
                   str(row.get("text") or ""), str(row.get("sender_name") or "?"),
                   bool(row.get("outgoing")), bool(row.get("deleted")))


@lru_cache(maxsize=192)
def _batch(lines):
    return tuple(_decode(lines))


def _mirror_rows(stream):
    # A Life append invalidates the combined evidence index. Still read every
    # mirror to EOF: an edit, unlink, malformed tail or failed read must be seen.
    # Key only parsing by exact UTF-8-decoded lines (universal newlines). Keep
    # at most 24 Mi characters / 98,304 lines of keys, not an unbounded profile.
    while lines := stream.readlines(96 * 1024):
        if len(lines) <= 512 and sum(map(len, lines)) <= 128 * 1024:
            yield from _batch(tuple(lines))
        else:
            yield from _decode(lines)


def verified_ids(root, events, current, *, by_peer=None):
    """Check all mirrors once; keep an optional per-peer shortlist for the scoped join.

    Build it from *this* evidence, not the last election's potentially mutable
    rows. Neither a missing mirror nor membership in this shortlist grants
    permission to show an event. The scoped reader checks the current set,
    audience, author, topic, revision and bytes again under the archive guard.
    """
    import memory_provenance as provenance
    candidates = {}
    if by_peer is None:
        by_peer = {}
    else:
        by_peer.clear()
    # Scan in journal order. A revision election normally leaves just one
    # candidate per key; don't allocate a list and pair for every message.
    for eid, event in events.items():
        if eid not in current or event.get("source") != "botapi":
            continue
        key = provenance.telegram_message_key(event)
        if key is None:
            continue
        scope, native = key
        if scope not in candidates:
            candidates[scope] = {}
            by_peer[scope] = []
        group = candidates[scope]
        by_peer[scope].append(eid)
        prior = group.get(native)
        if prior is None:
            group[native] = eid
        elif isinstance(prior, list):
            prior.append(eid)
        else:
            group[native] = [prior, eid]
    if not candidates:
        return current
    blocked = set()
    for path in (root/"groups").glob("*.jsonl"):
        if not re.fullmatch(r"-?\d+(?:__topic__\d+)?", path.stem):
            continue
        peer = path.stem.partition("__topic__")[0]
        try:
            if path.is_symlink():
                raise ValueError()
            with path.open(encoding="utf-8") as rows:
                for account, native, body, sender, outgoing, deleted in _mirror_rows(rows):
                    scope = f"botapi:{account}:{peer}"
                    group = candidates.get(scope)
                    items = group.get(native) if group else None
                    if items is None:
                        continue
                    for eid in items if isinstance(items, list) else (items,):
                        event = events[eid]
                        text = body
                        if not outgoing and not (event.get("meta") or {}).get("is_dm"):
                            text = f"{sender}: {body}"
                        if not outgoing:
                            text = text.strip()
                        if deleted or text != event.get("text"):
                            blocked.add(eid)
        except (ValueError, OSError):
            for scope, items in by_peer.items():
                if scope.endswith(":"+peer):
                    blocked.update(items)
    return current.difference(blocked) if blocked else current
