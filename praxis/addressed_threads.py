# -*- coding: utf-8 -*-
"""Адресный рефлекс памяти (desire-a03780224e).

Для «в работе» собираем только ожидающие ответа реплики из telegram-followup.
Участники определяются по транспорту, а не по упоминанию имени. Открытые нити
досье остаются в карточках: присутствие в комнате не делает их текущим делом.
"""

from __future__ import annotations

import time

MAX_ITEMS = 6


def _present_ids(ctx) -> set[str]:
    """tg-id присутствующих этого хода: транспорт + principal. Без ctx — пусто."""
    out: set[str] = set()
    try:
        room = ctx.room_id if getattr(ctx, "room_id", None) is not None else ctx.chat_id
        if room is not None:
            from agent import _room_window  # локальный импорт: цикл зависимостей
            for row in _room_window(room):
                sender = row.get("sender_id")
                if sender not in (None, "", 0):
                    out.add(str(sender))
    except Exception:
        pass
    principal = getattr(ctx, "principal_id", None)
    if principal:
        out.add(str(principal))
    return out


def _pending_followups(ids: set[str], peer: object) -> list[dict]:
    """Pending-следы ledger, адресованные этому ходу: по user id или peer комнаты."""
    if not ids and peer in (None, ""):
        return []
    try:
        from telegram_followups import _load
        data = _load()
    except Exception:
        return []
    now = time.time()
    out = []
    for item in data.get("items") or []:
        if item.get("status") != "pending":
            continue
        if now > float(item.get("expires_at") or 0):
            continue
        uid = item.get("target_user_id")
        p = str(item.get("target_peer_id") or "")
        if (uid and str(uid) in ids) or (peer is not None and p == str(peer)):
            out.append(item)
    return out


def collect(ctx=None) -> tuple[str, ...]:
    """Строки адресных нитей для snap['addressed_threads']. Пусто — значит пусто."""
    ids = _present_ids(ctx)
    if not ids:
        return ()
    peer = ctx.chat_id if ctx is not None else None
    lines: list[str] = []
    seen: set[str] = set()

    # Выжимка — МОИ слова адресату:
    # 15.11.2026 «Имя (follow-up, без ответа): текст» читалось как реплика адресата
    # (её собственная проверка кадра, AbstractDL #126467), поэтому направление и автор
    # названы словами, как в остальных следах ledger («я сказала: …»).
    for item in _pending_followups(ids, peer):
        label = str(item.get("target_label") or item.get("target_user_id") or "?")
        excerpt = str(item.get("sent_excerpt") or "")[:80]
        line = f"follow-up к {label}, ответа нет; я сказала: {excerpt}"
        if line not in seen:
            seen.add(line)
            lines.append(line)

    return tuple(lines[:MAX_ITEMS])
