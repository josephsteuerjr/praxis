"""Small, dependency-free Markdown renderer for outbound Matrix text.

This is deliberately a bounded subset, not a browser or a CommonMark implementation.
It accepts the markup Praxis actually writes, emits only Matrix's permitted HTML tags,
and treats raw HTML as text.  The returned plain body is a readable fallback; callers
must omit ``formatted_body`` when no markup was recognised.
"""
from __future__ import annotations

import html
import re
from bisect import bisect_left
from urllib.parse import urlsplit


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_HR = re.compile(r"^ {0,3}((?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_ULIST = re.compile(r"^ {0,3}[-+*][ \t]+(.+)$")
_OLIST = re.compile(r"^ {0,3}(\d{1,9})[.)][ \t]+(.+)$")
_LANGUAGE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_ALLOWED_SCHEMES = frozenset({"http", "https", "ftp", "mailto", "magnet"})
_MAX_NESTING = 12


def render(text: str) -> tuple[str, str | None]:
    """Return ``(plain_body, formatted_body_or_none)`` for an outbound message."""
    if not isinstance(text, str) or not text:
        return text, None
    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    plain, formatted_html, recognised = _blocks(normalised.split("\n"), 0)
    if not recognised:
        return text, None
    return plain, formatted_html


def _blocks(lines: list[str], depth: int) -> tuple[str, str, bool]:
    plain_blocks: list[str] = []
    html_blocks: list[str] = []
    recognised = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        fence = _FENCE.match(line)
        if fence:
            marker, info = fence.group(1), fence.group(2).strip()
            language = info.split()[0] if info else ""
            content: list[str] = []
            i += 1
            while i < len(lines):
                closing = _FENCE.match(lines[i])
                if (closing and closing.group(1)[0] == marker[0]
                        and len(closing.group(1)) >= len(marker)
                        and not closing.group(2).strip()):
                    i += 1
                    break
                content.append(lines[i])
                i += 1
            code = "\n".join(content)
            class_attr = ""
            if _LANGUAGE.fullmatch(language):
                class_attr = f' class="language-{html.escape(language, quote=True)}"'
            plain_blocks.append(code)
            html_blocks.append(f"<pre><code{class_attr}>{html.escape(code)}</code></pre>")
            recognised = True
            continue

        heading = _HEADING.match(line)
        if heading:
            level = len(heading.group(1))
            plain, rendered, marked = _inline(heading.group(2), depth + 1)
            plain_blocks.append(plain)
            html_blocks.append(f"<h{level}>{rendered}</h{level}>")
            recognised = True
            i += 1
            continue

        if _HR.match(line):
            plain_blocks.append("———")
            html_blocks.append("<hr />")
            recognised = True
            i += 1
            continue

        quote = _QUOTE.match(line)
        if quote and depth < _MAX_NESTING:
            quoted: list[str] = []
            while i < len(lines):
                match = _QUOTE.match(lines[i])
                if not match:
                    break
                quoted.append(match.group(1))
                i += 1
            plain, rendered, marked = _blocks(quoted, depth + 1)
            plain_blocks.append(plain)
            html_blocks.append(f"<blockquote>{rendered}</blockquote>")
            recognised = True
            continue

        unordered = _ULIST.match(line)
        ordered = _OLIST.match(line)
        if unordered or ordered:
            is_ordered = ordered is not None
            items: list[tuple[str, str]] = []
            start = 1
            if ordered:
                start = int(ordered.group(1))
            while i < len(lines):
                match = (_OLIST if is_ordered else _ULIST).match(lines[i])
                if not match:
                    break
                item_text = match.group(2) if is_ordered else match.group(1)
                item_plain, item_html, marked = _inline(item_text, depth + 1)
                prefix = f"{match.group(1)}. " if is_ordered else "• "
                items.append((prefix + item_plain, item_html))
                recognised = True
                i += 1
            tag = "ol" if is_ordered else "ul"
            start_attr = f' start="{start}"' if is_ordered and start != 1 else ""
            plain_blocks.append("\n".join(item[0] for item in items))
            html_blocks.append(
                f"<{tag}{start_attr}>" + "".join(f"<li>{item[1]}</li>" for item in items)
                + f"</{tag}>"
            )
            continue

        paragraph = [line]
        i += 1
        while i < len(lines) and lines[i].strip() and not _starts_block(lines[i], depth):
            paragraph.append(lines[i])
            i += 1
        inline_parts = [_inline(part, depth + 1) for part in paragraph]
        plain_blocks.append("\n".join(part[0] for part in inline_parts))
        html_blocks.append(
            "<p>" + "<br />\n".join(part[1] for part in inline_parts) + "</p>"
        )
        recognised = recognised or any(part[2] for part in inline_parts)

    return "\n\n".join(plain_blocks), "\n".join(html_blocks), recognised


def _starts_block(line: str, depth: int) -> bool:
    return bool(
        _FENCE.match(line) or _HEADING.match(line) or _HR.match(line)
        or (_QUOTE.match(line) and depth < _MAX_NESTING)
        or _ULIST.match(line) or _OLIST.match(line)
    )


def _inline(text: str, depth: int = 0, *, allow_links: bool = True) -> tuple[str, str, bool]:
    """Render inline markup while producing the matching readable plain fallback."""
    if depth > _MAX_NESTING:
        return text, html.escape(text), False
    # Match brackets once for the whole inline string.  Looking for each unmatched
    # opener's closer independently turns a plain string of '[' into quadratic work.
    backtick_closers = _backtick_pairs(text)
    brackets = _matching_delimiters(text, "[", "]", backtick_closers) if allow_links else {}
    parentheses = _matching_delimiters(text, "(", ")", backtick_closers) if allow_links else {}
    emphasis_openers, protected_until = _emphasis_openers(
        text, brackets, parentheses, allow_links, backtick_closers,
    )
    # If one opener has no valid closer, no later opener of the same delimiter
    # can acquire one: every candidate is validated independently of the opener.
    # Remembering that failed frontier keeps repeated unmatched stars linear.
    emphasis_failures: dict[str, int] = {}
    plain: list[str] = []
    rendered: list[str] = []
    recognised = False
    i = 0

    def literal(value: str) -> None:
        plain.append(value)
        rendered.append(html.escape(value))

    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text) and text[i + 1] in r"\\`*_{}[]()#+-.!|>~":
            literal(text[i + 1])
            recognised = True
            i += 2
            continue
        if char == "\n":
            plain.append("\n")
            rendered.append("<br />\n")
            i += 1
            continue
        if char == "`":
            run = _marker_run_end(text, i, "`") - i
            end = backtick_closers.get(i)
            if end is not None:
                code = text[i + run:end].replace("\n", " ")
                if len(code) >= 2 and code[0] == code[-1] == " " and code.strip():
                    code = code[1:-1]
                plain.append(code)
                rendered.append(f"<code>{html.escape(code)}</code>")
                recognised = True
                i = end + run
                continue
            # An unmatched run is literal as a whole. Retrying its suffix as a
            # shorter opener both invents markup and repeats suffix searches.
            literal(text[i:i + run])
            i += run
            continue
        if allow_links and char == "[":
            link = _parse_link(text, i, brackets, parentheses)
            if link is not None:
                end, label, destination = link
                label_plain, label_html, label_marked = _inline(
                    label, depth + 1, allow_links=False,
                )
                safe_url = _safe_url(destination)
                shown = label_plain if label_plain == destination else f"{label_plain} ({destination})"
                plain.append(shown)
                if safe_url is not None:
                    rendered.append(
                        f'<a href="{html.escape(safe_url, quote=True)}">{label_html}</a>'
                    )
                else:
                    rendered.append(html.escape(shown))
                recognised = True
                i = end
                continue
        delimiter = None
        tag = None
        if text.startswith(("**", "__", "~~"), i):
            delimiter = text[i:i + 2]
            tag = {"**": "strong", "__": "strong", "~~": "del"}[delimiter]
        elif char in "*_":
            delimiter = char
            tag = "em"
        if delimiter is not None and tag is not None:
            after = i + len(delimiter)
            intraword_underscore = (
                delimiter.startswith("_") and i > 0 and after < len(text)
                and text[i - 1].isalnum() and text[after].isalnum()
            )
            if (not intraword_underscore and after < len(text)
                    and not text[after].isspace()):
                failed_from = emphasis_failures.get(delimiter)
                if failed_from is not None and after >= failed_from:
                    end = None
                else:
                    end = _delimiter_close(
                        text, after, delimiter, emphasis_openers, protected_until,
                    )
                    if end is None:
                        emphasis_failures[delimiter] = after
                if end is not None:
                    inner_plain, inner_html, inner_marked = _inline(
                        text[after:end], depth + 1, allow_links=allow_links,
                    )
                    plain.append(inner_plain)
                    rendered.append(f"<{tag}>{inner_html}</{tag}>")
                    recognised = True
                    i = end + len(delimiter)
                    continue
        literal(char)
        i += 1
    return "".join(plain), "".join(rendered), recognised


def _marker_run_end(text: str, start: int, marker: str) -> int:
    """Return a run boundary without copying the remaining input suffix."""
    end = start + 1
    while end < len(text) and text[end] == marker:
        end += 1
    return end


def _backtick_pairs(text: str) -> dict[int, int]:
    """Pair code delimiters linearly, treating their contents as inert."""
    runs: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        if text[i] != "`":
            i += 1
            continue
        end = _marker_run_end(text, i, "`")
        runs.append((i, end - i))
        i = end
    # The next equal-length run closes a code span; every run inside that span
    # is content, not a delimiter for a later span. Reverse indexing makes the
    # lookup O(1), and jumping past the closer keeps the whole pass linear.
    next_same: list[int | None] = [None] * len(runs)
    latest: dict[int, int] = {}
    for index in range(len(runs) - 1, -1, -1):
        size = runs[index][1]
        next_same[index] = latest.get(size)
        latest[size] = index
    pairs: dict[int, int] = {}
    index = 0
    while index < len(runs):
        start = runs[index][0]
        # Backslash escapes matter only outside a code span. An escaped opener
        # is literal; the same backslash before a later closer is inert content.
        if start > 0 and text[start - 1] == "\\":
            slashes = 0
            cursor = start - 1
            while cursor >= 0 and text[cursor] == "\\":
                slashes += 1
                cursor -= 1
            if slashes % 2:
                index += 1
                continue
        closer = next_same[index]
        if closer is not None:
            pairs[runs[index][0]] = runs[closer][0]
            index = closer + 1
        else:
            index += 1
    return pairs


def _delimiter_close(
    text: str,
    start: int,
    delimiter: str,
    openers: dict[tuple[str, int], list[int]],
    protected: list[int],
) -> int | None:
    position = start
    while (position := text.find(delimiter, position)) >= 0:
        # Inline code and complete links are rendered as atomic constructs.  Their
        # markers cannot close an emphasis span outside them, even when the marker
        # pair itself looks like a valid closing delimiter.
        protected_end = protected[position]
        if protected_end > position:
            position = protected_end
            continue
        candidate = position
        run_end = position + len(delimiter)
        while run_end < len(text) and text[run_end] == delimiter[0]:
            run_end += 1
        run_length = run_end - position
        if len(delimiter) == 1 and delimiter in "*_" and run_length > 1:
            # A paired run belongs to nested strong emphasis, not to this outer
            # single marker.  In an odd run the final marker closes the outer
            # emphasis only when the content really has a strong opener.
            if run_length % 2 == 0:
                position = run_end
                continue
            if _has_nested_opener(openers, start, position, delimiter[0], 2):
                candidate = run_end - 1
        elif len(delimiter) == 2 and delimiter[0] in "*_" and run_length > 2:
            # A long closing run first closes the nested construct matching its
            # parity: one marker for odd runs, a strong pair for even runs.  The
            # final pair belongs to the outer strong span.  Without that nested
            # opener, close at the first pair and leave extra markers literal.
            nested_size = 1 if run_length % 2 else 2
            if _has_nested_opener(
                openers, start, position, delimiter[0], nested_size,
            ):
                candidate = run_end - 2
        if candidate == start or text[candidate - 1].isspace():
            position = run_end
            continue
        backslashes = 0
        cursor = candidate - 1
        while cursor >= 0 and text[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2 == 0:
            return candidate
        position = run_end
    return None


def _emphasis_openers(
    text: str,
    brackets: dict[int, int],
    parentheses: dict[int, int],
    allow_links: bool,
    backtick_closers: dict[int, int],
) -> tuple[dict[tuple[str, int], list[int]], list[int]]:
    """Index real openers and O(1) atomic-range skips in one pass.

    Closing an odd run only needs to know whether a nested opener exists in a
    range.  A sorted position index answers that in O(log n), without rescanning
    the prefix for every candidate or treating markers inside code as markup.
    ``protected[position]`` points past the atomic code/link range containing
    that position, so closer searches skip inert markers without a logarithmic
    range lookup for every marker.  Link contents are rendered by their own
    recursive ``_inline`` pass and cannot affect an emphasis span outside them.
    """
    positions: dict[tuple[str, int], list[int]] = {
        (marker, size): [] for marker in "*_" for size in (1, 2)
    }
    protected = [0] * len(text)

    def protect(start: int, end: int) -> None:
        # Ranges are disjoint and consumed atomically below, so total fill work
        # across the whole input is linear even when every token is a code span.
        for position in range(start, end):
            protected[position] = end
    i = 0
    while i < len(text):
        if (text[i] == "\\" and i + 1 < len(text)
                and text[i + 1] in r"\\`*_{}[]()#+-.!|>~"):
            i += 2
            continue
        if text[i] == "`":
            run = _marker_run_end(text, i, "`") - i
            end = backtick_closers.get(i)
            if end is not None:
                protect(i, end + run)
                i = end + run
                continue
            i += run
            continue
        if allow_links and text[i] == "[":
            link = _parse_link(text, i, brackets, parentheses)
            if link is not None:
                protect(i, link[0])
                i = link[0]
                continue
        if text[i] not in "*_":
            i += 1
            continue
        marker = text[i]
        run_end = i + 1
        while run_end < len(text) and text[run_end] == marker:
            run_end += 1
        size = run_end - i
        intraword_underscore = (
            marker == "_" and i > 0 and run_end < len(text)
            and text[i - 1].isalnum() and text[run_end].isalnum()
        )
        if run_end < len(text) and not text[run_end].isspace() and not intraword_underscore:
            # The inline parser consumes a long opening run as strong pairs from
            # left to right, followed by one emphasis marker for an odd remainder.
            # Index every such possible nested opener, including the third star in
            # ***both***, rather than discarding the whole run when its size > 2.
            cursor = i
            remaining = size
            while remaining >= 2:
                positions[(marker, 2)].append(cursor)
                cursor += 2
                remaining -= 2
            if remaining:
                positions[(marker, 1)].append(cursor)
        i = run_end
    return positions, protected


def _has_nested_opener(
    openers: dict[tuple[str, int], list[int]],
    start: int,
    end: int,
    marker: str,
    size: int,
) -> bool:
    positions = openers[(marker, size)]
    index = bisect_left(positions, start)
    return index < len(positions) and positions[index] < end


def _matching_delimiters(
    text: str, opener: str, closer: str, code_spans: dict[int, int] | None = None,
) -> dict[int, int]:
    """Return opener→closer pairs, ignoring escaped chars and code contents."""
    code_spans = code_spans or {}
    stack: list[int] = []
    pairs: dict[int, int] = {}
    i = 0
    while i < len(text):
        if text[i] == "`" and i in code_spans:
            run = _marker_run_end(text, i, "`") - i
            i = code_spans[i] + run
            continue
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == opener:
            stack.append(i)
        elif text[i] == closer and stack:
            pairs[stack.pop()] = i
        i += 1
    return pairs


def _parse_link(
    text: str,
    start: int,
    brackets: dict[int, int],
    parentheses: dict[int, int],
) -> tuple[int, str, str] | None:
    label_end = brackets.get(start)
    if label_end is None or label_end + 1 >= len(text) or text[label_end + 1] != "(":
        return None
    label = text[start + 1:label_end]
    if not label:
        return None
    target_start = label_end + 1
    target_end = parentheses.get(target_start)
    if target_end is None:
        return None
    target = text[target_start + 1:target_end].strip()
    # An optional quoted title is not needed for Praxis messages; rejecting it here
    # keeps URL validation unambiguous instead of silently linking the wrong target.
    if target.startswith("<") and ">" in target:
        close = target.rfind(">")
        if target[close + 1:].strip():
            return None
        target = target[1:close]
    if not target or any(ch.isspace() for ch in target):
        return None
    return target_end + 1, label, target


def _safe_url(destination: str) -> str | None:
    destination = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|>~])", r"\1", destination)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in destination):
        return None
    try:
        parsed = urlsplit(destination)
        parsed.port  # Reject malformed explicit ports before a client sees the URL.
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return None
    if scheme in {"http", "https", "ftp"} and not parsed.hostname:
        return None
    if scheme == "magnet" and not (parsed.path or parsed.query):
        return None
    if scheme in {"mailto"} and not parsed.path:
        return None
    return destination
