"""
Praxis — почта (SMTP send + IMAP read). Без новых зависимостей (stdlib smtplib/imaplib).

Креды из env (держать в .deploy.env, gitignored):
  PRAXIS_EMAIL_ADDR, PRAXIS_EMAIL_PASS
Хосты (дефолты Mailfence):
  PRAXIS_SMTP_HOST=smtp.mailfence.com  PRAXIS_SMTP_PORT=465 (SSL)
  PRAXIS_IMAP_HOST=imap.mailfence.com  PRAXIS_IMAP_PORT=993 (SSL)

Почта — отдельный КАНАЛ. Исходящее по умолчанию owner-направлено (она шлёт, когда владелец просит);
автономная отправка — за env PRAXIS_EMAIL_AUTONOMOUS. Входящее от незнакомца не должно тянуть
приватку (scope как у unknown) — это гейтит вызывающий код в agent.py.
"""
from __future__ import annotations

import email as _email
import hashlib
import imaplib
import logging
import os
import re
import smtplib
import ssl
from contextlib import contextmanager, suppress
from email.header import decode_header, make_header
from email.message import EmailMessage
from pathlib import Path
from typing import Callable
import frame_language
import mail_text
from mail_delivery import DeliveryResult, as_delivery_result, reason_parts, reason_text

# Суммарный кап на вложения (байты, до base64-накрутки ~33%+). Mailfence реально
# принимает сильно больше, но необъявленный гигантский файл в исходящем — это не
# «отправка письма», а сюрприз адресату; выше кап — отказ ДО соединения, целиком.
_ATTACH_TOTAL_MAX = 20 * 1024 * 1024

log = logging.getLogger("praxis-mail")

# модульные ссылки — чтобы легко мокать в тестах
SMTP_SSL = smtplib.SMTP_SSL
IMAP4_SSL = imaplib.IMAP4_SSL


def _cfg() -> dict:
    return {
        "addr": os.getenv("PRAXIS_EMAIL_ADDR", "").strip(),
        "pw": os.getenv("PRAXIS_EMAIL_PASS", ""),
        "smtp_host": os.getenv("PRAXIS_SMTP_HOST", "smtp.mailfence.com"),
        "smtp_port": int(os.getenv("PRAXIS_SMTP_PORT", "465") or 465),
        "imap_host": os.getenv("PRAXIS_IMAP_HOST", "imap.mailfence.com"),
        "imap_port": int(os.getenv("PRAXIS_IMAP_PORT", "993") or 993),
    }


def configured() -> bool:
    c = _cfg()
    return bool(c["addr"] and c["pw"])


def _decode(s: str | None) -> str:
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


# Кап причины в ответе. Обрезка сама по себе законна, молчаливая обрезка — нет: полная
# причина всегда лежит в логе praxis-mail (`log.warning(..., exc_info=True)`), и ответ
# обязан сказать, что хвост там. Та же форма, что `agent._clip_reason`.
_REASON_CHARS = 400

# Ошибки, при которых сервер ЯВНО отказался принять письмо: адресат/отправитель отвергнут,
# команда не поддержана, DATA отбита кодом. Тут «не отправилось» — правда. Ошибки логина и
# соединения сюда НЕ входят: их и так ловит стадия, а слова «сервер отказался принять
# письмо» про неверный пароль были бы такой же неточностью, только с другой стороны.
_REFUSED = (
    smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused,
    smtplib.SMTPNotSupportedError, smtplib.SMTPDataError,
)


def _clip_reason(text: object, limit: int = _REASON_CHARS) -> str:
    return reason_text(**reason_parts(text, limit))


@frame_language.pinned
def send(to: str, subject: str, body: str, attachments: list[str] | None = None, *,
         before_transfer: Callable[[tuple[str, str, int]], bool] | None = None) -> DeliveryResult:
    """One SMTP attempt; coded outcome plus a str-compatible localized receipt."""
    c = _cfg()
    if not configured():
        return DeliveryResult('not_configured')
    to = (to or '').strip()
    if '@' not in to:
        return DeliveryResult('bad_address', to=to)
    msg = EmailMessage()
    msg['From'] = c['addr']
    msg['To'] = to
    msg['Subject'] = subject or frame_language.text('mail.result.no_subject')
    msg.set_content(body or '')
    attached: list[tuple[str, int]] = []
    total = 0
    for path in (attachments or []):
        p = Path(path)
        try:
            data = p.read_bytes()
        except OSError as e:
            return DeliveryResult('attachment_unreadable', path=str(p),
                                  **reason_parts(f'{type(e).__name__}: {e}', _REASON_CHARS))
        total += len(data)
        if total > _ATTACH_TOTAL_MAX:
            return DeliveryResult('attachment_cap', total=total, cap=_ATTACH_TOTAL_MAX,
                                  paths=tuple(str(Path(a)) for a in attachments or []))
        import mimetypes
        mime, _enc = mimetypes.guess_type(p.name)
        main, sub = (mime or 'application/octet-stream').split('/', 1)
        msg.add_attachment(data, maintype=main, subtype=sub, filename=p.name)
        attached.append((p.name, len(data)))
    subject_sent = str(msg['Subject'])
    refusals = {}
    def message_fields():
        return dict(to=to, subject=subject_sent, attached=tuple(attached),
                    refused=repr(refusals) if isinstance(refusals, dict) and refusals else '')
    stage = 'connect'
    try:
        ctx = ssl.create_default_context()
        with SMTP_SSL(c['smtp_host'], c['smtp_port'], context=ctx, timeout=30) as s:
            stage = 'login'
            s.login(c['addr'], c['pw'])
            # Scheduled sends are cancellable during connection/login. Only a
            # committed claim for this exact account allows the DATA phase.
            if before_transfer is not None and not before_transfer((c['addr'], c['smtp_host'], c['smtp_port'])):
                return DeliveryResult('withheld')
            stage = 'transfer'
            refusals = s.send_message(msg) or {}
            stage = 'accepted'
    except Exception as e:
        log.warning('send failed at stage=%s', stage, exc_info=True)
        reason = reason_parts(f'{type(e).__name__}: {e}', _REASON_CHARS)
        if stage == 'accepted':
            return DeliveryResult('accepted_close', **message_fields(), **reason)
        if stage != 'transfer' or isinstance(e, _REFUSED):
            kind = 'refused' if isinstance(e, _REFUSED) else 'pre_send'
            return DeliveryResult(kind, stage=stage, **reason)
        return DeliveryResult('unknown', **message_fields(), **reason)
    return DeliveryResult('accepted', **message_fields())


def _extract_body(m) -> str:
    return mail_text.parse_message(m)["body"]


def legacy_key(msg: dict, body: str) -> str:
    """Original mailbox fallback key, also used for callers without RFC822 bytes."""
    raw = "|".join([msg.get("from", ""), msg.get("subject", ""), msg.get("date", ""), body[:200]])
    return "sha:" + hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _legacy_match(m, msg: dict) -> dict:
    """Reproduce the pre-MIME body before display normalization, for comparison only.

    The old fetch kept only the first plain part or a single decoded payload.
    Don't match by an empty body, a clipped prefix, or a hidden MIME part.
    """
    children = m.get_payload() if m.is_multipart() else [m]
    if any(p.get_content_type() not in ('text/plain', 'text/html') or p.get_filename() is not None
           or p.get_content_disposition() == 'attachment' for p in children):
        return {}
    part = m
    if m.is_multipart():
        if m.get_content_type() not in ('multipart/alternative', 'multipart/mixed'):
            return {}
        plain = [p for p in children if p.get_content_type() == 'text/plain']
        if len(plain) != 1 or (len(children) > 1 and m.get_content_subtype() != 'alternative'):
            return {}
        part = plain[0]
    try:
        body = (part.get_payload(decode=True) or b'').decode(part.get_content_charset() or 'utf-8').strip()
    except (LookupError, ValueError):
        return {}
    if not body or len(body) >= 1500:
        return {}
    return {'legacy_key': legacy_key(msg, body), 'legacy_body_sha256': hashlib.sha256(body.encode()).hexdigest()}


def _message(raw: bytes) -> dict:
    m = _email.message_from_bytes(raw)
    msg = {
        'from': _decode(m.get('From')),
        'subject': _decode(m.get('Subject')),
        'date': m.get('Date', ''),
        **mail_text.parse_message(m),
        'msg_id': (m.get('Message-ID') or '').strip(),
    }
    if not msg['msg_id']:
        msg['wire_key'] = 'rfc822:' + hashlib.sha256(raw).hexdigest()
        msg.update(_legacy_match(m, msg))
    return msg


_PAGE = 12
_MAX_IMAP_NUMBER = 2**32 - 1


def _number(data, *, minimum=1):
    if len(data) == 1 and isinstance(data[0], bytes) and re.fullmatch(rb'[0-9]{1,10}', data[0]):
        value = int(data[0])
        if minimum <= value <= _MAX_IMAP_NUMBER:
            return value
    raise imaplib.IMAP4.error('invalid IMAP number')


@contextmanager
def readonly_inbox(cfg):
    """One EXAMINE snapshot. Sequence numbers never outlive this session."""
    client = IMAP4_SSL(cfg['imap_host'], cfg['imap_port'], timeout=30,
                       ssl_context=ssl.create_default_context())
    try:
        client.login(cfg['addr'], cfg['pw'])
        status, counts = client.select('INBOX', readonly=True)
        if status != 'OK':
            raise imaplib.IMAP4.error('EXAMINE refused')
        validity = _number(client.response('UIDVALIDITY')[1])
        yield client, _number(counts, minimum=0), validity
        updated = client.response('UIDVALIDITY')[1]
        if updated != [None] and _number(updated) != validity:
            raise imaplib.IMAP4.error('unstable UIDVALIDITY')
    finally:
        # A failed logout of this read-only session cannot undo the read.
        with suppress(OSError, imaplib.IMAP4.error):
            client.logout()


def _uids(client, first, last):
    # UID SEARCH <sequence-set> returns UIDs for precisely these message
    # positions, NOT a UID range. EXPUNGE can renumber positions mid-search.
    status, data = client.uid('SEARCH', None, f'{first}:{last}')
    if (status != 'OK' or len(data) != 1 or not isinstance(data[0], bytes)
            or client.response('EXPUNGE')[1] != [None]):
        raise imaplib.IMAP4.error('unstable UID search')
    parts = data[0].split()
    if len(parts) != last - first + 1:
        raise imaplib.IMAP4.error('incomplete UID search')
    uids = sorted(_number([v]) for v in parts)
    if len(set(uids)) != len(uids):
        raise imaplib.IMAP4.error('ambiguous UID search')
    return uids


def inbox_page(client, count, after):
    """At most 12 UIDs plus a backlog count; never enumerate the whole folder."""
    if not count:
        return [], 0
    start = max(1, count - _PAGE + 1)
    tail = _uids(client, start, count)
    if after is None:
        return tail, 0  # No implicit import of older mail on first activation.
    if start == 1 or tail[0] <= after:
        return [uid for uid in tail if uid > after], 0
    # The first new UID is at or before the tail. Probe by position, not
    # UID arithmetic: even a gap of billions costs at most 32 probes.
    low, high = 1, start
    while low < high:
        mid = (low + high) // 2
        if _uids(client, mid, mid)[0] <= after:
            low = mid + 1
        else:
            high = mid
    end = low + _PAGE - 1
    page = _uids(client, low, end) if low != start else tail
    if page[0] <= after:
        raise imaplib.IMAP4.error('inconsistent UID search')
    return page, count - end


def read_uid(client, uid):
    status, data = client.uid('FETCH', str(uid), '(UID BODY.PEEK[])')
    literals = [i for i, item in enumerate(data) if isinstance(item, tuple)]
    if status != 'OK' or len(literals) != 1:
        raise imaplib.IMAP4.error('missing message')
    i = literals[0]
    header, raw = data[i]
    # imaplib splits a literal into (prefix, bytes), suffix. UID may come
    # on either side. Do not mistake a separate unsolicited FLAGS update
    # for the identity of these bytes.
    trailer = data[i + 1] if i + 1 < len(data) else b''
    # Servers may also include a flags change in this same FETCH response.
    attributes = re.sub(rb'FLAGS \([^()]*\) ', b'', header, flags=re.I)
    suffix = re.sub(rb' FLAGS \([^()]*\)', b'', trailer, flags=re.I)
    if not (re.fullmatch(rb'\d+ \((?:UID \d+ )?BODY\[\] \{\d+\}', attributes, re.I)
            and re.fullmatch(rb'(?: UID \d+)?\)', suffix, re.I)
            and re.findall(rb'UID (\d+)', attributes + suffix, re.I) == [str(uid).encode()]
            and header.endswith(b'{' + str(len(raw)).encode() + b'}')):
        raise imaplib.IMAP4.error('invalid UID body')
    msg = _message(raw)
    # The same Message-ID may be reused for different deliveries. Retain
    # evidence beyond the clipped text for this incremental importer too.
    if msg['msg_id']:
        msg['wire_key'] = 'rfc822:' + hashlib.sha256(raw).hexdigest()
    return msg


def fetch(limit: int = 5, unseen_only: bool = False, *, readonly: bool = False) -> list[dict]:
    """Latest mail first. Keep the shared parser's normalized text and its extent.

    Without Message-ID, identify the full RFC822 bytes, not a display excerpt.
    Legacy comparison passes only fingerprints. Attachments are listed by name.
    """
    c = _cfg()
    if not configured():
        return []
    out: list[dict] = []
    M = None
    try:
        ctx = ssl.create_default_context()
        M = IMAP4_SSL(c["imap_host"], c["imap_port"], ssl_context=ctx,
                      **({'timeout': 30} if readonly else {}))
        M.login(c["addr"], c["pw"])
        if readonly:
            # Never fall back to a writable selection or a fetch setting \\Seen.
            if M.select('INBOX', readonly=True)[0] != 'OK':
                raise imaplib.IMAP4.error('EXAMINE refused')
        else:
            M.select("INBOX")
        typ, data = M.search(None, "UNSEEN" if unseen_only else "ALL")
        if readonly and typ != 'OK':
            raise imaplib.IMAP4.error('SEARCH refused')
        ids = (data[0].split() if (data and data[0]) else [])[-int(limit):]
        for i in reversed(ids):
            typ, msgdata = M.fetch(i, '(BODY.PEEK[])' if readonly else '(RFC822)')
            if typ != "OK" or not msgdata or not msgdata[0]:
                if readonly:
                    raise imaplib.IMAP4.error('FETCH refused')
                continue
            out.append(_message(msgdata[0][1]))
    except Exception:
        if readonly:
            raise  # The background poll reports errors separately from an empty inbox.
        log.warning("fetch упал", exc_info=True)
    finally:
        if M is not None:
            try:
                M.logout()
            except Exception:
                pass
    return out
