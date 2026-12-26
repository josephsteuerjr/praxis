"""
Praxis mailroom — толстый клиент почты: поллинг, хэши, хранилище. Stdlib + mailer.

Идея: отделить её «тонкий» дорогой голос от тупой-дешёвой почтовой комнаты. Mailroom
поллит IMAP (через mailer.fetch), каждому НОВОМУ письму присваивает короткий хэш, хранит
`memory/mailbox.json`, и шлёт SMTP только по одобрению Егора. Токенов LLM не тратит.
Для нового письма создаются два независимых durable-события: `mail_owner` Егору и
`mail_received` её раннеру. Старые записи без `notification_events` не backfill'ятся.

Состояние письма (`status`):
    new       — пришло, ждёт её черновика
    drafted   — она составила ответ (mail_draft_reply), ждёт approve Егора
    approved  — Егор одобрил из mini-app/кнопкой → отправитель подхватит и зашлёт
    sent      — отправлено по SMTP
    rejected  — Егор отклонил черновик
    sending / send_unknown — не повторять вслепую: исход SMTP может быть неизвестен

Её тонкие тулы (в agent.py): `mail_read(hash)` — тело письма по хэшу (только то, что он дал);
`mail_draft_reply(hash, body)` — ставит черновик (status=drafted). НЕ отправляет — это делает
mailroom по approve. Так она остаётся тонкой и безопасной (human-in-the-loop на отправке).

Честный индекс `index_block()` инжектится ей в контекст (хартбит/таск-окно/owner-личка): она
ЗНАЕТ, что в ящике, не тратя tool-call на «проверить». Тул — только чтобы ДЕЙСТВОВАТЬ.
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import json
import logging
import os
import re
from email import policy
from email.parser import HeaderParser
from pathlib import Path

import mailer
import notification_text
from core import events as core_events, file_state

log = logging.getLogger("praxis-mailroom")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
MAILBOX = BASE / "memory" / "mailbox.json"

HASH_LEN = 4  # короткий base32 (32^4 ≈ 1M) — не слишком длинный, коллизии редки и обрабатываются
OPEN_STATUSES = ("new", "drafted", "approved")  # «в ящике» для индекса
_B32 = "abcdefghijklmnopqrstuvwxyz234567"  # base32 без padding, нижний регистр


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="minutes")


def _load() -> dict:
    try:
        d = json.loads(MAILBOX.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("mailbox is not a JSON object")
        return d
    except FileNotFoundError:
        return {}


def _save(box: dict) -> None:
    file_state.replace_text(MAILBOX, json.dumps(box, ensure_ascii=False, indent=0))


def _locked():
    return file_state.locked(MAILBOX.with_name(MAILBOX.name + ".lock"))


def _dedup_key(msg: dict) -> str:
    """Стабильный ключ письма для дедупа между поллами: Message-ID или хэш заголовков+тела."""
    mid = (msg.get("msg_id") or "").strip()
    if mid:
        return mid
    raw = "|".join([msg.get("from", ""), msg.get("subject", ""),
                    msg.get("date", ""), (msg.get("body", "") or "")[:200]])
    return "sha:" + hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _new_hash(box: dict) -> str:
    used = set(box.keys())
    for _ in range(64):
        h = "".join(_B32[b % 32] for b in os.urandom(HASH_LEN))
        if h not in used:
            return h
    # практически недостижимо; деградируем на длинный хэш
    return base64.b32encode(os.urandom(5)).decode("ascii").lower()[:HASH_LEN + 2]


def _short_from(frm: str) -> str:
    """«Имя <a@b>» -> короткое читаемое (имя или адрес)."""
    frm = (frm or "").strip()
    m = re.match(r"\s*\"?([^\"<]+?)\"?\s*<", frm)
    if m and m.group(1).strip():
        return m.group(1).strip()[:32]
    m = re.search(r"<([^>]+)>", frm)
    if m:
        return m.group(1).strip()[:32]
    return frm[:32] or "?"


def ingest(messages: list[dict]) -> list[dict]:
    """Завести НОВЫЕ письма (дедуп по Message-ID). -> список добавленных записей (для уведомления).

    messages — как из mailer.fetch(): [{from, subject, date, body, msg_id}].
    """
    with _locked():
        box = _load()
        seen = {e.get("key") for e in box.values()}
        added = []
        for msg in messages or []:
            key = _dedup_key(msg)
            if key in seen:
                continue
            h = _new_hash(box)
            entry = {
                "hash": h,
                "key": key,
                "from": (msg.get("from") or "").strip(),
                "subject": (msg.get("subject") or "").strip() or "(без темы)",
                "body": (msg.get("body") or "").strip(),
                "body_truncated": bool(msg.get("body_truncated")),
                "body_chars": int(msg.get("body_chars") or len(msg.get("body") or "")),
                "content_kind": str(msg.get("content_kind") or "plain"),
                "attachments": list(msg.get("attachments") or []),
                "notification_events": {},
                "date": (msg.get("date") or "").strip(),
                "msg_id": (msg.get("msg_id") or "").strip(),
                "status": "new",
                "draft": "",
                "added": _now(),
            }
            box[h] = entry
            seen.add(key)
            added.append(entry)
        if added:
            _save(box)
    if added:
        ensure_notifications()
    return added


def _notification_key(entry: dict, recipient: str) -> str:
    digest = hashlib.sha256(str(entry.get("key") or "").encode("utf-8", "replace")).hexdigest()[:24]
    return f"mail:{recipient}:{digest}"


def ensure_notifications() -> bool:
    """Repair new-mail event intents; legacy entries are deliberately not backfilled."""
    # Hold the mailbox lock across the local journal append and receipt. A turn woken
    # by that append can read the stored letter, but its write waits for this commit.
    with _locked():
        box = _load()
        changed = False
        for entry in box.values():
            states = entry.get("notification_events")
            if not isinstance(states, dict):
                continue
            for recipient, kind in (("owner", "mail_owner"), ("agent", "mail_received")):
                if states.get(recipient) == "emitted":
                    continue
                event = core_events.emit(
                    kind, "mailroom", notification_text.mail_payload(entry),
                    dedup_key=_notification_key(entry, recipient),
                )
                if event is not None:
                    states[recipient] = "emitted"
                    changed = True
        if changed:
            _save(box)
        return changed


def get(h: str) -> dict | None:
    return _load().get((h or "").strip().lower())


def _set_status(entry: dict, status: str) -> None:
    entry["status"] = status
    entry[f"{status}_at"] = _now()


def _transition(h: str, status: str, *, allowed: tuple[str, ...], require_draft=False) -> bool:
    with _locked():
        box = _load()
        entry = box.get((h or "").strip().lower())
        if not entry or entry.get("status") not in allowed:
            return False
        if require_draft and not (entry.get("draft") or "").strip():
            return False
        _set_status(entry, status)
        _save(box)
        return True


def set_draft(h: str, body: str) -> bool:
    """Draft only. Replacing an approved draft revokes the old approval."""
    with _locked():
        box = _load()
        entry = box.get((h or "").strip().lower())
        if not entry or entry.get("status") in {"sent", "sending", "send_unknown"}:
            return False
        entry["draft"] = (body or "").strip()
        _set_status(entry, "drafted")
        _save(box)
        return True


def approve(h: str) -> bool:
    """Approve Егора из mini-app/кнопкой: drafted -> approved."""
    return _transition(h, "approved", allowed=("drafted",), require_draft=True)


def reject(h: str) -> bool:
    return _transition(h, "rejected", allowed=("drafted", "new"))


def mark_sent(h: str) -> bool:
    return _transition(h, "sent", allowed=("approved", "sending"))


def pending_approved() -> list[dict]:
    """Одобренные черновики, готовые к SMTP-отправке (для цикла-отправителя)."""
    return [e for e in _load().values() if e.get("status") == "approved" and (e.get("draft") or "").strip()]


def list_open() -> list[dict]:
    """«В ящике»: new/drafted/approved, новые сверху."""
    items = [e for e in _load().values() if e.get("status") in OPEN_STATUSES]
    items.sort(key=lambda e: e.get("added", ""), reverse=True)
    return items


def _reply_address(entry: dict) -> str:
    # SMTP must receive precisely one sender mailbox, never a group or address list.
    value = entry.get("from") or ""
    if "\r" in value or "\n" in value:
        return ""
    try:
        parsed = HeaderParser(policy=policy.default).parsestr("From: " + value)["From"]
        if parsed.defects or len(parsed.addresses) != 1 or any(g.display_name for g in parsed.groups):
            return ""
        addr = parsed.addresses[0]
        return addr.addr_spec if addr.username and addr.domain else ""
    except (AttributeError, ValueError):
        return ""


def reply_address(h: str) -> str:
    """Single reply address from the stored From header."""
    return _reply_address(get(h) or {})


def send_approved(h: str, *, expected_draft: str | None = None) -> str:
    """Owner action: claim the exact stored draft, then send without holding the mailbox lock."""
    h = (h or "").strip().lower()
    with _locked():
        box = _load()
        entry = box.get(h)
        if not entry:
            return f"Нет письма с хэшем {h}."
        status = entry.get("status")
        if status == "sent":
            return "Это письмо уже отправлено."
        if status in {"sending", "send_unknown"}:
            return "Исход предыдущей отправки не установлен; не повторяю без проверки."
        draft = (entry.get("draft") or "").strip()
        if not draft or status not in {"drafted", "approved"}:
            return "Нет черновика для отправки."
        if expected_draft is None and status != "approved":
            return "Сначала нужно одобрить черновик."
        if expected_draft is not None and draft != expected_draft:
            return "Черновик изменился; прочитай его и одобри заново."
        to = _reply_address(entry)
        if not to:
            return "Не разобрала единственный адрес отправителя."
        subject = (entry.get("subject") or "").strip()
        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject if subject else "Re:"
        # Normalise old folded inbox entries before the durable sending claim too:
        # EmailMessage rejects embedded newlines before SMTP is even attempted.
        subject = mailer.normalise_subject(subject)
        _set_status(entry, "sending")
        _save(box)

    # A crash/exception leaves 'sending' fail-closed; SMTP acceptance may be unknown.
    out = mailer.send(to, subject, draft)
    if out.startswith("Отправлено"):
        mark_sent(h)
    else:
        next_status = "send_unknown" if out.startswith("НЕ ЗНАЮ") else "approved"
        _transition(h, next_status, allowed=("sending",))
        log.warning("send_approved %s не подтверждён: %s", h, out)
    return out


def index_block(max_items: int = 12, *, exclude_hashes: set[str] | None = None) -> str:
    """Честный компактный индекс ящика для её контекста (хэш · от · тема · статус).

    Она видит это всегда-свежим и потому ДЕЙСТВУЕТ тулом (mail_read/mail_draft_reply),
    а не ПРОВЕРЯЕТ тулом. Пусто — вернуть '' (блок не инжектится)."""
    excluded = exclude_hashes or set()
    items = [entry for entry in list_open() if entry.get("hash") not in excluded][:max_items]
    if not items:
        return ""
    lines = []
    for e in items:
        subj = (e.get("subject") or "")[:60]
        lines.append(f"- {e['hash']} · {_short_from(e.get('from',''))} · «{subj}» · {e.get('status')}")
    return "\n".join(lines)
