"""Edition flat Telegram archives constrain current life evidence, including old indexes."""
import json
import re
from collections import defaultdict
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


def verified_ids(root, events, current):
    import memory_provenance as provenance
    candidates = defaultdict(list)
    for eid in current:
        event = events.get(eid) or {}
        if event.get("source") == "botapi" and (key := provenance.telegram_message_key(event)):
            candidates[key].append((eid,event))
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
                    for eid, event in candidates.get((f"botapi:{account}:{peer}", native), ()):
                        text = body
                        if not outgoing and not (event.get("meta") or {}).get("is_dm"):
                            text = f"{sender}: {body}"
                        if not outgoing:
                            text = text.strip()
                        if deleted or text != event.get("text"):
                            blocked.add(eid)
        except (ValueError, OSError):
            for (key,_), items in candidates.items():
                if key.endswith(":"+peer):
                    blocked.update(eid for eid,event in items)
    return current.difference(blocked)
