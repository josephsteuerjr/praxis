"""Per-reply destinations. Only harness metadata can issue a direct route."""
from __future__ import annotations

import re


def reference(direct):
    if not isinstance(direct, dict):
        return None
    chat, source = direct.get("chat_id"), direct.get("source")
    mid = direct.get("message_id", "")
    if source == "window" and chat == "window" and mid == "":
        return "owner:window"
    if (source == "telegram" and isinstance(chat, str) and isinstance(mid, str)
            and re.fullmatch(r"[1-9][0-9]{0,19}", chat)
            and re.fullmatch(r"[1-9][0-9]{0,19}", mid)):
        return f"owner:telegram:{chat}:{mid}"
    return None


def collect(messages):
    # Rebuild from the exact live or resumed tape. No selection survives a call.
    options = {}
    for message in messages or ():
        if not isinstance(message, dict) or "owner_direct" not in message:
            continue
        direct = message["owner_direct"]
        ref = reference(direct) if message.get("role") == "user" else None
        if ref is None:
            options[None] = None  # invalid marker must not silently default to the turn
        else:
            options[ref] = (direct["chat_id"], direct.get("message_id", ""))
    return options


def resolve(options, choice, reply_to):
    """Return (direct chat or None for turn, anchor), or None to block."""
    if not isinstance(choice, str):
        return None
    choice = choice.strip()
    if choice == "turn" or (not choice and not options):
        return None, reply_to
    selected = options.get(choice)
    if not selected:
        return None
    chat, mid = selected
    if reply_to and str(reply_to).strip() not in (mid, "#" + mid):
        return None
    return chat, mid
