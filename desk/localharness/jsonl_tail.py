"""Exact line tail without reading an entire growing archive into memory."""
from pathlib import Path


def tail_lines(path: Path, count: int | None, *, accept=None) -> list[str]:
    """Apply an optional source predicate before counting the tail."""
    count = max(1, int(count)) if count is not None else None
    lines = []
    try:
        with Path(path).open('rb') as src:
            src.seek(0, 2)
            end = src.tell()
            carry = b''
            last = True
            while end > 0:
                size = min(65536, end)
                end -= size
                src.seek(end)
                parts = (src.read(size) + carry).split(b'\n')
                if last and not parts[-1]:
                    parts.pop()
                last = False
                carry = parts.pop(0) if end else b''
                for part in reversed(parts):
                    line = part.rstrip(b'\r').decode('utf8', 'replace')
                    if accept is None or accept(line):
                        lines.append(line)
                        if len(lines) == count:
                            return lines[::-1]
    except OSError:
        return []
    return lines[::-1]
