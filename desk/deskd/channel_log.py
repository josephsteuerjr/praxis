"""Python desktop channel output: one active log, one rotation, separate old diagnostics.

The supervisor owns the tree and redirects both handles *before* Python starts,
so even a channel that cannot import leaves its traceback. Windows cannot rename
that open file. Only the writer copies and truncates it; it must also reset the
inherited file offset, or the next Windows write can leave a multi-GB NUL hole.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import threading
import time

LIMIT = 5 * 1024 * 1024
_BLOCK = 128 * 1024
_HOLE = bytes(_BLOCK)
POLLS = frozenset('/api/' + part for part in (
    'who', 'home', 'state', 'health', 'pulse', 'rooms/freeze', 'chat/window', 'chats',
    'runs', 'forge/live'))
_POLL_BYTES = {path.encode() for path in POLLS}
_POLL = re.compile(rb'(\d{4}-\d\d-\d\d \d\d:\d\d):\d\d,\d{3} INFO '
                   rb'((?:127\.0\.0\.1|::1) "GET (/api/[a-z/-]+)" 200 \d+)\r?\n')
_PENDING = re.compile(r'deskapp\.pending-([0-9a-f]{24})\.log')


def _plain(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, 'st_file_attributes', 0) & 0x400)


def prepare(path: Path) -> None:
    """Move oversized pre-rotation logs aside without copying them at startup."""
    # One small grace period for both names. Never retry a rename once the
    # supervisor can have opened the file to pass it to the child.
    deadline = time.monotonic() + .1
    for old in (path, path.with_suffix('.log.1')):
        try:
            info = old.lstat()
            if _plain(info) and info.st_size > 2 * LIMIT:
                pending = path.with_name('deskapp.pending-' + secrets.token_hex(12) + '.log')
                while True:
                    try:
                        old.rename(pending)
                        break
                    except PermissionError as exc:
                        remaining = deadline - time.monotonic()
                        if getattr(exc, 'winerror', None) not in (5, 32, 33) or remaining <= 0:
                            raise
                        time.sleep(min(.01, remaining))
        except FileNotFoundError:
            continue
        except OSError as exc:
            # A Windows reader may deny rename. Don't block the channel, and
            # don't allow ordinary rotation to discard that old file either.
            print(f'[python-supervisor] channel log cleanup deferred: {exc}', file=sys.stderr, flush=True)


def _zeros(count):
    return b'\0' * count if count < 4096 else b'\n[deskapp.log: %d NUL bytes omitted]\n' % count


def _compact(source, target, folder):
    """Stream arbitrary bytes, including logs with no newline for gigabytes."""
    seen = {}
    zeros = check_at = removed = 0
    continued = False
    while part := source.readline(_BLOCK):
        if part == _HOLE:
            zeros += _BLOCK
            seen.clear()
            continued = True
            continue
        complete = not continued and part.endswith(b'\n')
        continued = not part.endswith(b'\n')
        match = _POLL.fullmatch(part) if complete else None
        if match and match[3] in _POLL_BYTES:
            # First copy per minute, per route. Preserve changes in peer or
            # response size and start over at any intervening diagnostic.
            key = match[1], match[2]
            if seen.get(match[3]) == key:
                removed += 1
                continue
            seen[match[3]] = key
        else:
            seen.clear()
        if part.startswith(b'\0'):
            rest = part.lstrip(b'\0')
            zeros += len(part) - len(rest)
            if not rest:
                continue
            part = rest
        if zeros:
            target.write(_zeros(zeros))
            zeros = 0
        if part.endswith(b'\0'):
            rest = part.rstrip(b'\0')
            zeros = len(part) - len(rest)
            part = rest
        if target.tell() >= check_at:
            if shutil.disk_usage(folder).free < 64 * 1024 * 1024:
                raise OSError('low disk space; original channel log retained')
            check_at = target.tell() + 4 * 1024 * 1024
        if b'\0' in part:
            part = re.sub(rb'\0{4096,}', lambda m: _zeros(len(m[0])), part)
        target.write(part)
    if zeros:
        target.write(_zeros(zeros))
    return removed


def _stage(path):
    # Staging names belong to this log. If the child was killed during a
    # write, the original still exists. Do not follow links or truncate aliases.
    path.unlink(missing_ok=True)
    return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb')


def cleanup(folder: Path) -> None:
    """One writer per tree. A kill before replace leaves a retryable original."""
    from localharness.package_notice import replace_with_retry
    for old in folder.glob('deskapp.pending-*.log'):
        match = _PENDING.fullmatch(old.name)
        if not match:
            continue
        archive = folder / f'deskapp.legacy-{match[1]}.log'
        stage = None
        try:
            before = old.lstat()
            if not _plain(before) or archive.exists():
                continue
            stage = folder / f'deskapp.working-{match[1]}.log'
            with old.open('rb') as src, _stage(stage) as dest:
                if not os.path.samestat(before, os.fstat(src.fileno())):
                    raise OSError('channel log changed before read')
                skipped = _compact(src, dest, folder)
                dest.flush()
                os.fsync(dest.fileno())
                size = dest.tell()
            after = old.lstat()
            if (not os.path.samestat(before, after) or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns):
                raise OSError('channel log changed during cleanup')
            replace_with_retry(stage, old)
            old.rename(archive)
            logging.info('channel log %s: %d -> %d bytes; %d duplicate polls removed',
                         archive.name, before.st_size, size, skipped)
        except OSError as exc:
            logging.warning('channel log cleanup deferred: %s', exc)
        finally:
            try:
                if stage is not None:
                    stage.unlink(missing_ok=True)
            except OSError as exc:
                logging.warning('channel log staging cleanup: %s', exc)


class _Output:
    """Serialize regular Python output and logging on the existing descriptor."""
    def __init__(self, stream, path):
        self.stream, self.path = stream, path
        self.lock = threading.RLock()
        self.retry_at = 0
        # If a Windows reader refused the supervisor's rename, preserve the
        # *old* log for the next start. A transient failure after launch must
        # not disable rotation for the rest of the session.
        self.legacy = os.fstat(stream.fileno()).st_size > 2 * LIMIT

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def _rotate(self, fd, size):
        backup = self.path.with_suffix('.log.1')
        if backup.exists():
            previous = backup.lstat()
            if not _plain(previous) or previous.st_size > 2 * LIMIT:
                raise OSError('channel backup retained for inspection on next start')
        stage = self.path.with_name('deskapp.rotating.log')
        with self.path.open('rb') as src, _stage(stage) as dest:
            info = os.fstat(fd)
            if not _plain(info) or not os.path.samestat(info, os.fstat(src.fileno())):
                raise OSError('channel output changed')
            if size > 2 * LIMIT:
                # The reader or disk was busy long enough to miss a rotation.
                # Keep the latest full window without making an unbounded copy.
                src.seek(size - LIMIT)
                dest.write(b'[deskapp.log: %d old bytes aged out]\n' % (size - LIMIT))
            shutil.copyfileobj(src, dest, _BLOCK)
            if src.tell() != size:
                raise OSError('channel output changed while rotating')
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(stage, backup)
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)

    def write(self, text):
        with self.lock:
            if len(text) > _BLOCK:
                return sum(self.write(text[i:i+_BLOCK]) for i in range(0, len(text), _BLOCK))
            fd = self.stream.fileno()
            size = os.lseek(fd, 0, os.SEEK_END)
            if self.legacy and size <= LIMIT:
                self.legacy = False
            if size >= LIMIT and not self.legacy and time.monotonic() >= self.retry_at:
                try:
                    self._rotate(fd, size)
                except OSError as exc:
                    self.retry_at = time.monotonic() + 5
                    os.lseek(fd, 0, os.SEEK_END)
                    self.stream.write(f'[deskapp.log] rotation deferred: {exc}\n')
            return self.stream.write(text)


def install(path: Path) -> None:
    """Only on supervised desktop launch, never on a console, pipe or server."""
    from localharness.windows_paths import Path as FilePath
    path = FilePath(path)
    try:
        info = path.lstat()
        if not _plain(info) or not all(stream and os.path.samestat(info, os.fstat(stream.fileno()))
                                       for stream in (sys.stderr, sys.stdout)):
            raise OSError('output not bound to a single regular desktop log')
        output = _Output(sys.stderr, path)
    except OSError as exc:
        logging.warning('channel log rotation unavailable: %s', exc)
        return
    sys.stdout = sys.stderr = output
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', force=True)
    threading.Thread(target=cleanup, args=(path.parent,), name='channel-log-cleanup', daemon=True).start()
