from __future__ import annotations

import frame_language
import reply_routes


@frame_language.pinned
def mark(message, *, room, current, source, message_id=""):
    marked = dict(message)
    marked["owner_direct"] = {
        "chat_id": str(room), "source": str(source), "message_id": str(message_id or "")}
    note = frame_language.text(
        "native.owner_input.direct", p0=str(room), p1=str(current.kind),
        route=reply_routes.reference(marked["owner_direct"]) or "")
    content = marked.get("content")
    if isinstance(content, list):
        marked["content"] = [*content, {"type": "text", "text": note}]
    else:
        marked["content"] = str(content or "") + "\n" + note
    return marked
