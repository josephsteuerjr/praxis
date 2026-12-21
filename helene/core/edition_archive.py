"""Edition flat Telegram archives constrain current life evidence, including old indexes."""
import json
import re
from collections import defaultdict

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
                for raw in rows:
                    if not raw.strip(): continue
                    row = json.loads(raw)
                    if not isinstance(row, dict): raise ValueError()
                    native = str(row.get("source_message_id") or "")
                    if row.get("source") != "botapi" or not native.isdecimal():
                        continue
                    account = row.get("telegram_account") or "legacy"
                    for eid,event in candidates.get((f"botapi:{account}:{peer}",int(native)), ()):
                        text = str(row.get("text") or "")
                        if not row.get("outgoing") and not (event.get("meta") or {}).get("is_dm"):
                            text = f"{row.get('sender_name') or '?'}: {text}"
                        if not row.get("outgoing"): text = text.strip()
                        if row.get("deleted") or text != event.get("text"):
                            blocked.add(eid)
        except (ValueError, OSError):
            for (key,_), items in candidates.items():
                if key.endswith(":"+peer):
                    blocked.update(eid for eid,event in items)
    return current.difference(blocked)
