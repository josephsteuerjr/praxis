"""
Praxis mailroom — толстый клиент почты: поллинг, хэши, хранилище. Stdlib + mailer.

Идея: отделить её «тонкий» дорогой голос от тупой-дешёвой почтовой комнаты. Mailroom
поллит IMAP (через mailer.fetch), каждому НОВОМУ письму присваивает короткий хэш, хранит
`memory/mailbox.json`, и шлёт SMTP только по одобрению владельца. Токенов LLM не тратит.

Состояние письма (`status`):
    new       — пришло, ждёт её черновика
    drafted   — она составила ответ (mail_draft_reply), ждёт approve владельца
    approved  — владелец одобрил из mini-app/кнопкой → отправитель подхватит и зашлёт
    sent      — отправлено по SMTP
    rejected  — владелец отклонил черновик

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
from functools import wraps
from pathlib import Path

import mailer
import mail_text
import frame_language
from core.file_state import locked, replace_text

log = logging.getLogger("praxis-mailroom")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
MAILBOX = BASE / "memory" / "mailbox.json"

HASH_LEN = 4  # короткий base32 (32^4 ≈ 1M) — не слишком длинный, коллизии редки и обрабатываются
OPEN_STATUSES = ("new", "drafted", "approved")  # «в ящике» для индекса
_B32 = "abcdefghijklmnopqrstuvwxyz234567"  # base32 без padding, нижний регистр


def _now() -> str:
    return _dt.datetime.now().isoformat(timespec="minutes")


def _load(*, strict=False) -> dict:
    try:
        d = json.loads(MAILBOX.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not all(isinstance(row, dict) for row in d.values()):
            raise ValueError('invalid mailbox')
        return d
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def _writer(fn):
    """A poll must never replace a concurrent authored draft with its old copy."""
    @wraps(fn)
    def write(*args, **kwargs):
        with locked(MAILBOX.with_suffix('.lock')):
            return fn(*args, **kwargs)
    return write


def _save(box: dict) -> None:
    replace_text(MAILBOX, json.dumps(box, ensure_ascii=False, indent=0))


def _dedup_key(msg: dict) -> str:
    return ((msg.get('msg_id') or '').strip() or msg.get('wire_key')
            or mailer.legacy_key(msg, msg.get('body') or ''))


def _same_legacy(entry: dict, msg: dict) -> bool:
    # Old keys cover only the first 200 characters. Confirm the entire saved
    # letter, never just the key or a similar-looking normalized rendering.
    return (entry.get('from') == msg['from'].strip()
            and entry.get('subject') == (msg['subject'].strip() or '(без темы)')
            and entry.get('date') == msg['date'].strip()
            and hashlib.sha256((entry.get('body') or '').encode()).hexdigest() == msg['legacy_body_sha256'])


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


class InboxBindingChanged(ValueError):
    """The stored cursor must not be reused for a different profile or account."""


class UIDValidityChanged(ValueError):
    """Server UIDs no longer refer to the same mailbox generation."""


def _inbox_binding(cfg, owner):
    if not owner or not cfg['addr'] or not cfg['pw']:
        raise InboxBindingChanged
    fields = [owner, cfg['addr'], cfg['imap_host'], cfg['imap_port'], 'INBOX']
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _read_cursor(path, binding):
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    if (not isinstance(state, dict) or state.get('version') != 1
            or any(type(state.get(k)) is not int or not 0 <= state[k] < 2**32
                   for k in ('after', 'uidvalidity', 'before_start'))
            or not state['uidvalidity']):
        raise ValueError('invalid inbox cursor')
    if state.get('binding') != binding:
        raise InboxBindingChanged
    return state


def poll_inbox(enabled, owner_stamp):
    """Read one bounded page. Never hold the draft lock while on IMAP.

    Freeze the initial boundary before reading bodies. Thereafter only advance
    *after* durable ingest; a crash between files causes a deduplicated replay.
    """
    path = MAILBOX.parent / '.control' / 'inbox-cursor.json'
    with locked(path.with_suffix('.lock')):
        if not enabled():
            return None
        cfg = mailer._cfg()
        binding = _inbox_binding(cfg, owner_stamp())

        def active():
            if not enabled():
                return False
            if _inbox_binding(mailer._cfg(), owner_stamp()) != binding:
                raise InboxBindingChanged
            return True

        state = _read_cursor(path, binding)
        with mailer.readonly_inbox(cfg) as (client, count, validity):
            if state and state['uidvalidity'] != validity:
                raise UIDValidityChanged
            if not active():
                return None
            page, remaining = mailer.inbox_page(client, count, state['after'] if state else None)
            if state is None:
                if not active():
                    return None
                state = dict(version=1, binding=binding, uidvalidity=validity,
                             after=page[0] - 1 if page else 0, before_start=count - len(page))
                replace_text(path, json.dumps(state))
            messages = []
            for uid in page:
                if not active():
                    return None
                messages.append(mailer.read_uid(client, uid))
        if not active():
            return None
        added = ingest(messages[::-1]) if messages else []
        if page:
            state['after'] = page[-1]
            replace_text(path, json.dumps(state))
        return dict(fetched=len(messages), added=len(added), remaining=remaining,
                    before_start=state['before_start'])


def _matches_pre_cursor(old: dict, msg: dict) -> bool:
    # Pre-MIME rows have no comparable rendering. Keep their original
    # Message-ID policy rather than duplicating drafts on upgrade. The rolling
    # sample already recorded MIME extent but not wire identity for ID mail.
    return ('body_chars' not in old or
            (old.get('from') == msg['from'].strip()
             and old.get('subject') == (msg['subject'].strip() or '(без темы)')
             and old.get('date') == msg['date'].strip()
             and all(old.get(k) == msg.get(k) for k in
                     ('body', 'body_chars', 'body_truncated', 'content_kind', 'attachments'))))


@_writer
def ingest(messages: list[dict]) -> list[dict]:
    """Завести НОВЫЕ письма (дедуп по Message-ID). -> список добавленных записей (для уведомления).

    Keep MIME metadata when supplied. Never infer a legacy message's original length.
    """
    box = _load(strict=True)
    seen = {(bool(e.get('msg_id')), e.get('key')): e for e in box.values()}
    old_ids = {e['msg_id']: e for e in box.values() if e.get('msg_id') and not e.get('wire_key')}
    wires = {e['wire_key'] for e in box.values() if e.get('wire_key')}
    added = []
    for msg in messages or []:
        key = _dedup_key(msg)
        identity = (bool((msg.get('msg_id') or '').strip()), key)
        wire = msg.get('wire_key') if identity[0] else None
        if identity in seen:
            if not wire or wire in wires or (key in old_ids and _matches_pre_cursor(old_ids[key], msg)):
                continue
        legacy = msg.get('legacy_key')
        if legacy and (old := seen.get((False, legacy))) and _same_legacy(old, msg):
            continue
        h = _new_hash(box)
        entry = {
            "hash": h,
            "key": key,
            "from": (msg.get("from") or "").strip(),
            "subject": (msg.get("subject") or "").strip() or "(без темы)",
            "subject_missing": not bool((msg.get("subject") or "").strip()),
            "body": msg.get("body") or "",
            "date": (msg.get("date") or "").strip(),
            "msg_id": (msg.get("msg_id") or "").strip(),
            "status": "new",
            "draft": "",
            "added": _now(),
        }
        for field in ("body_chars", "body_truncated", "content_kind"):
            if field in msg:
                entry[field] = msg[field]
        if "attachments" in msg:
            entry["attachments"] = list(msg["attachments"] or [])
        if wire:
            entry['wire_key'] = wire
            wires.add(wire)
        box[h] = entry
        seen[identity] = entry
        added.append(entry)
    if added:
        _save(box)
    return added


def subject_text(entry: dict) -> str:
    if entry.get('subject_missing') is True:
        return frame_language.text('mail.result.no_subject')
    return str(entry.get('subject') or '')


@frame_language.pinned
def body_extent(entry: dict) -> str:
    """Receipt truncation is distinct from preview and tool-result limits."""
    kept = len(entry.get('body') or '')
    total = entry.get('body_chars')
    if isinstance(total, int) and total > kept:
        return frame_language.text('mail.result.body_clipped', kept=kept, total=total)
    if entry.get('body_truncated') or (total is None and kept == 1500):
        # A previous fetch stopped at 1500 without recording whether there was more.
        return frame_language.text('mail.result.legacy_limit')
    return ''


@frame_language.pinned
def body_text(entry: dict) -> str:
    """Render stored evidence, not an assertion that attachments were read."""
    notes = []
    if extent := body_extent(entry):
        notes.append(extent)
    if names := entry.get('attachments'):
        notes.append(frame_language.text('mail.result.attachment_names',
                                         names=json.dumps(names, ensure_ascii=False)))
    body = entry.get('body') or frame_language.text('mail.result.empty_body')
    return '\n'.join(notes + ['', body]) if notes else body


@frame_language.pinned
def preview_data(e: dict, n: int = mail_text.PREVIEW_LIMIT) -> dict:
    preview, cut = mail_text.preview(e.get('body') or '', n)
    return {"hash": e.get("hash"), "from": e.get("from", ""), "subject": subject_text(e),
            "status": e.get("status", ""), "date": e.get("date", ""),
            "preview": preview, "preview_truncated": cut,
            "body_truncated": e.get("body_truncated"), "body_chars": e.get("body_chars"),
            "attachment_name_count": len(e.get("attachments") or []),
            "has_draft": bool((e.get("draft") or "").strip())}


def get(h: str) -> dict | None:
    return _load().get((h or "").strip().lower())


@_writer
def set_draft(h: str, body: str) -> bool:
    """Её черновик ответа: status -> drafted, ждёт approve владельца."""
    h = (h or "").strip().lower()
    box = _load(strict=True)
    e = box.get(h)
    if not e or e.get("status") == "sent":
        return False
    e["draft"] = (body or "").strip()
    e["status"] = "drafted"
    e["drafted_at"] = _now()
    _save(box)
    return True


@_writer
def set_status(h: str, status: str) -> bool:
    h = (h or "").strip().lower()
    box = _load(strict=True)
    e = box.get(h)
    if not e:
        return False
    e["status"] = status
    e[f"{status}_at"] = _now()
    _save(box)
    return True


def approve(h: str) -> bool:
    """Approve владельца из mini-app/кнопкой: drafted -> approved (отправитель подхватит)."""
    e = get(h)
    if not e or e.get("status") != "drafted" or not (e.get("draft") or "").strip():
        return False
    return set_status(h, "approved")


def reject(h: str) -> bool:
    e = get(h)
    if not e or e.get("status") not in ("drafted", "new"):
        return False
    return set_status(h, "rejected")


def mark_sent(h: str) -> bool:
    return set_status(h, "sent")


def pending_approved() -> list[dict]:
    """Одобренные черновики, готовые к SMTP-отправке (для цикла-отправителя)."""
    return [e for e in _load().values() if e.get("status") == "approved" and (e.get("draft") or "").strip()]


def list_open(*, strict=False) -> list[dict]:
    """«В ящике»: new/drafted/approved, новые сверху."""
    items = [e for e in _load(strict=strict).values() if e.get("status") in OPEN_STATUSES]
    items.sort(key=lambda e: e.get("added", ""), reverse=True)
    return items


def reply_address(h: str) -> str:
    """Адрес для ответа на письмо по хэшу (из заголовка From)."""
    e = get(h)
    if not e:
        return ""
    frm = e.get("from", "")
    m = re.search(r"<([^>]+)>", frm)
    return (m.group(1) if m else frm).strip()


@frame_language.pinned
def send_approved(h: str) -> str:
    """One explicit owner-approved attempt; ledger decisions use outcome codes."""
    e = get(h)
    if not e:
        return mailer.DeliveryResult('missing', hash=h)
    draft = (e.get('draft') or '').strip()
    if not draft:
        return mailer.DeliveryResult('no_draft')
    if e.get('status') == 'sent':
        return mailer.DeliveryResult('already_sent')
    to = reply_address(h)
    if '@' not in to:
        return mailer.DeliveryResult('bad_reply', to=to)
    subj = subject_text(e).strip()
    if not subj.lower().startswith('re:'):
        subj = 'Re: ' + subj if subj else 'Re:'
    out = mailer.as_delivery_result(mailer.send(to, subj, draft))
    if out.outcome == 'accepted':
        mark_sent(h)
    else:
        log.warning('send_approved %s outcome=%s: %s', h, out.outcome, out)
    return out


@frame_language.pinned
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
        subject = subject_text(e)
        subj = subject[:60] + ("…" if len(subject) > 60 else "")
        lines.append(f"- {e['hash']} · {_short_from(e.get('from',''))} · «{subj}» · {e.get('status')}")
    return "\n".join(lines)
