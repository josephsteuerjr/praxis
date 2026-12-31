"""Read-only file browser for the owner's desktop. Never use a client path as a base."""
from __future__ import annotations

import base64
import codecs
import heapq
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from . import readers

_PAGE = 250
_CHUNK = 512 * 1024
_IMAGES = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp", ".gif": "gif"}
_TEXT = frozenset("""
.md .mdx .markdown .txt .rst .log .csv .tsv .py .pyi .rs .ts .tsx .js .jsx .cjs .mjs
.css .html .htm .xml .sql .sh .ps1 .toml .yaml .yml .tex .diff .patch .go .c .cpp .h .json .jsonl
""".split())
# Entries stay visible but cannot be traversed or read. No configuration exports,
# access stores, raw mail/chat databases or arbitrary binary downloads.
_PROTECTED = frozenset("""
.git .ssh .aws .gnupg .cache .secrets .control .state .host_ops .outbox .panel .buffers .logs
private access credentials secrets keys auth sessions cookies devices
 .env .npmrc .netrc id_rsa id_ed25519
""".split())
_SENSITIVE = re.compile(
    r"(?:^|[-_. ])(?:llm|auth|oauth|credentials?|tokens?|secrets?|passwd|passwords?|"
    r"cookies?|session|api[-_]?key|private[-_]?key|known_ids|telegram_contacts|"
    r"config|settings|devices?|env)(?:$|[-_. ])", re.I)
_STRUCTURED = frozenset({".json", ".jsonl", ".toml", ".yaml", ".yml", ".log"})
_SKIP_INDEX = frozenset({"node_modules", "__pycache__", "venv", "site-packages", "runs", "_forge_orphans_archive", "deployments", "rooms", "dialogues"})


def locked(parents, name):
    # Existing Markdown locations (including the owner's private inbox)
    # remain accessible. Never open the separate top-level private store.
    if (parents == ["workspace", "inbox"] and name == "private") or (parents == ["soul"] and name == "CONFIG.md"):
        return False
    return name.casefold() in _PROTECTED or bool(_SENSITIVE.search(name)) or name.endswith((".pem", ".key", ".kdbx", ".session"))


def parts_for(path):
    if not isinstance(path, str) or len(path) > 4096:
        raise ValueError()
    parts = path.split("/") if path else []
    if any(not name or name in (".", "..") or "/" in name or "\\" in name or ":" in name
           or "\x00" in name or name != name.rstrip(". ") or locked(parts[:i], name) for i, name in enumerate(parts)):
        raise ValueError()
    return parts


@contextmanager
def directory(parts):
    """The Linux service pins every component by descriptor, including during search."""
    root = readers.tree().resolve(strict=True)
    if os.name == "nt":  # local fixture runs
        for name in parts:
            root = root / name
            if root.is_symlink() or root.is_junction() or not root.is_dir():
                raise ValueError()
        yield root
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in parts:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def kind_for(path):
    suffix = Path(path).suffix.lower()
    if suffix in _IMAGES:
        return "image"
    if suffix in _STRUCTURED and not path.startswith(("workspace/", "docs/", "soul/", "memory/people/", "memory/notes/")):
        return "other"
    if suffix in _TEXT or Path(path).name in ("Dockerfile", "Makefile", "LICENSE", "NOTICE"):
        return "text"
    return "other"


def entries(parts, query, deep):
    """One directory normally. Recursive filename search only on explicit request."""
    stack = [parts]
    while stack:
        here = stack.pop()
        try:
            with directory(here) as root, os.scandir(root) as listing:
                for item in listing:
                    name = item.name
                    try:
                        name.encode("utf-8")
                        folder = item.is_dir(follow_symlinks=False)
                        closed = locked(here, name) or item.is_symlink() or (os.name == "nt" and Path(item.path).is_junction())
                        if folder and deep and not closed and not name.startswith(".") and name not in _SKIP_INDEX:
                            stack.append([*here, name])
                        if query and query not in name.casefold():
                            continue
                        info = item.stat(follow_symlinks=False)
                        path = "/".join((*here, name))
                        if not folder and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                            closed = True
                        kind = "locked" if closed else "folder" if folder else kind_for(path)
                        yield dict(path=path, kind=kind, size=info.st_size, mtime=info.st_mtime)
                    except (OSError, UnicodeError):
                        continue
        except OSError:
            if here == parts:
                raise


def listing(path, query="", deep=False, order="", offset=0):
    parts = parts_for(path)
    query = query.strip().casefold()
    if len(query) > 256 or (deep and len(query) < 2) or offset < 0:
        raise ValueError()
    def rank(row):
        return (row["kind"] != "folder", -row["mtime"] if order == "date" else 0, row["path"].casefold(), row["path"])
    # Bounded memory on large directories. Keep enough sorted rows for the requested page.
    total = 0

    def counted():
        nonlocal total
        for row in entries(parts, query, deep):
            total += 1
            yield row

    rows = heapq.nsmallest(offset + _PAGE, counted(), key=rank)
    return dict(path=path, items=rows[offset:], total=total, offset=offset)


def read(path, offset=0, stamp=""):
    parts = parts_for(path)
    kind = kind_for(path)
    if not parts or kind == "other" or offset < 0:
        raise ValueError()
    with directory(parts[:-1]) as root:
        writable = os.access(root, os.W_OK) if os.name == "nt" else os.access(".", os.W_OK, dir_fd=root)
        name = parts[-1]
        if os.name == "nt":
            file = root / name
            if file.is_symlink() or not file.is_file():
                raise ValueError()
            handle = file.open("rb")
        else:
            handle = os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=root), "rb")
        with handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or offset > info.st_size:
                raise ValueError()
            mtime = str(info.st_mtime_ns)
            if offset and stamp != mtime:
                return {"error": "changed"}
            image = kind == "image"
            size = info.st_size
            if image and (offset or size > 12 * 1024 * 1024):
                return {"error": "large"}
            handle.seek(offset)
            limit = 12 * 1024 * 1024 if image else _CHUNK
            if path == "memory/notes/events.jsonl":
                limit = 2 * 1024 * 1024
            data = handle.read(min(size - offset, limit))
            if os.fstat(handle.fileno()).st_mtime_ns != info.st_mtime_ns:
                return {"error": "changed"}
    result = dict(path=path, size=size, mtime_ns=mtime, readonly=True)
    if image:
        result.update(image=base64.b64encode(data).decode("ascii"), mime="image/" + _IMAGES[Path(path).suffix.lower()])
    else:
        if b"\x00" in data:
            return {"error": "binary"}
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        result["text"] = decoder.decode(data, final=offset + len(data) == size)
        end = offset + len(data) - len(decoder.getstate()[0])
        if end < size:
            result["next"] = end
        result["readonly"] = not (writable and path.endswith(".md") and readers._md_in_groups(path)
                                  and not readers.md_readonly(path) and size <= readers._MD_CAP
                                  and not offset and "\ufffd" not in result["text"])
    return result


def routes(Route):
    import asyncio
    from aiohttp import web

    search_slot = asyncio.Semaphore(1)

    async def run(call, handler):
        if call.role != "owner":
            raise web.HTTPForbidden()
        try:
            return await asyncio.to_thread(handler)
        except (OSError, ValueError, OverflowError, RecursionError):
            raise web.HTTPNotFound() from None

    async def files(call):
        q = call.query
        deep = q.get("deep") == "1"

        def work():
            return listing(q.get("path", ""), q.get("q", ""), deep, q.get("order"), int(q.get("offset", "0")))

        if deep:
            async with search_slot:
                return await run(call, work)
        return await run(call, work)

    async def file(call):
        q = call.query
        return await run(call, lambda: read(q.get("path", ""), int(q.get("offset", "0")), q.get("mtime_ns", "")))

    return (Route("GET", "/api/window/files", files), Route("GET", "/api/window/file", file))
