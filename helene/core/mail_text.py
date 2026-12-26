"""Human-readable MIME text without third-party parser dependencies."""
from __future__ import annotations

import datetime as _dt
import email.utils
import re
from email.header import decode_header, make_header
from html.parser import HTMLParser

BODY_LIMIT = 12000
PREVIEW_LIMIT = 200

_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li",
    "main", "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "th",
    "thead", "tr", "ul",
}


def _header(value) -> str:
    try:
        return str(make_header(decode_header(str(value or ""))))
    except Exception:
        return str(value or "")


def _lines(text: str) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")


def _normalise(text: str) -> str:
    text = _lines(text)
    lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.suppressed = 0
        self.anchor = None
        self.anchor_href = ""

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in {"script", "style"}:
            self.suppressed += 1
            return
        if self.suppressed:
            return
        attrs = dict(attrs)
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "a" and self.anchor is None:
            self.anchor = []
            self.anchor_href = str(attrs.get("href") or "").strip()
        elif tag == "img":
            alt = _normalise(attrs.get("alt") or "")
            if alt:
                self.parts.append(alt)

    def handle_startendtag(self, tag, attrs):
        if tag.lower() in {"script", "style"}:
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"script", "style"}:
            self.suppressed = max(0, self.suppressed - 1)
            return
        if self.suppressed:
            return
        if tag == "a" and self.anchor is not None:
            label = _normalise("".join(self.anchor))
            href = self.anchor_href
            if href.lower().startswith(("https://", "http://", "mailto:")) and href not in label:
                label = f"{label} ({href})" if label else href
            self.parts.append(label)
            self.anchor = None
            self.anchor_href = ""
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.suppressed:
            return
        if self.anchor is not None:
            self.anchor.append(data)
        else:
            self.parts.append(data)

    def text(self) -> str:
        if self.anchor is not None:
            self.handle_endtag("a")
        return _normalise("".join(self.parts))


def _decode_part(part) -> str:
    try:
        raw = part.get_payload(decode=True)
    except Exception:
        raw = None
    if raw is None:
        value = part.get_payload()
        return value if isinstance(value, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset, "replace")
    except (LookupError, UnicodeError):
        return raw.decode("utf-8", "replace")


def _inline_parts(part, attachments, *, related_resource=False):
    raw_filename = part.get_filename()
    filename = _header(raw_filename or "").strip()
    if filename:
        attachments.append(filename)
    if raw_filename is not None or part.get_content_disposition() == "attachment":
        return  # Do not traverse an attached container.
    if part.get_content_maintype() == "message":
        return  # Forwarded messages are not part of the body.
    if part.get_content_maintype() != "multipart":
        if not related_resource:
            yield part
        return
    payload = part.get_payload()
    children = payload if isinstance(payload, (list, tuple)) else []
    if part.get_content_subtype() == "related" and children:
        # RFC 2387: explicit Content-ID first, otherwise the first child is the root.
        start = str(part.get_param("start") or "").strip()
        root = (next((child for child in children
                      if str(child.get("Content-ID") or "").strip() == start), None)
                if start else children[0])
        for child in children:
            yield from _inline_parts(child, attachments,
                                     related_resource=related_resource or child is not root)
    else:
        for child in children:
            yield from _inline_parts(child, attachments, related_resource=related_resource)


def parse_message(message, limit: int = BODY_LIMIT) -> dict:
    """Extract inline text, prefer plain over HTML, and name (not ingest) attachments."""
    plain, html, attachments = [], [], []
    for part in _inline_parts(message, attachments):
        try:
            content_type = part.get_content_type()
            if content_type == "text/plain":
                plain.append(_decode_part(part))
            elif content_type == "text/html":
                html.append(_decode_part(part))
        except Exception:
            continue
    # Only HTML and previews reflow whitespace. Code, tables and quoted text
    # retain horizontal spacing, indentation and blank lines in the letter.
    plain_text = _lines("\n\n".join(plain)).strip("\n")
    if not plain_text.strip():
        plain_text = ""
    html_text = ""
    if not plain_text and html:
        parser = _HTMLText()
        try:
            parser.feed("\n\n".join(html))
            parser.close()
            html_text = parser.text()
        except Exception:
            html_text = _normalise(re.sub(r"<[^>]+>", " ", "\n".join(html)))
    if plain_text:
        body, kind = plain_text, "plain"
    elif html_text:
        body, kind = html_text, "html"
    else:
        body, kind = "", "empty"
    size = max(1, int(limit))
    return {
        "body": body[:size],
        "body_truncated": len(body) > size,
        "body_chars": len(body),
        "content_kind": kind,
        "attachments": attachments,
    }


def preview(text: str, limit: int = PREVIEW_LIMIT) -> tuple[str, bool]:
    value = " ".join(str(text or "").split())
    size = max(1, int(limit))
    if len(value) <= size:
        return value, False
    return value[:size - 1].rstrip() + "…", True


def utc_date(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
        if parsed is None:
            return raw
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_dt.timezone.utc)
        return parsed.astimezone(_dt.timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    except (TypeError, ValueError, OverflowError):
        return raw
