"""Local file semantics shared by Life's reader, sidecars and offline tools.

A lock's unit on Windows is one byte (possibly beyond EOF); even an empty
service marker can be locked without manufacturing an enrollment witness.
The lifetime lease and the short-lived gate use different file descriptions.
Closing the description releases either POSIX flock or Windows LockFileEx.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import time


def acquire(handle, *, exclusive, wait=False):
    if os.name == 'nt':
        from forge_roots import _lock_windows
        while True:
            try:
                _lock_windows(handle, exclusive)
                return
            except OSError as exc:
                if exc.winerror != 33:  # ERROR_LOCK_VIOLATION, not an IO failure
                    raise
                if not wait:
                    raise BlockingIOError('Life file already leased') from exc
                time.sleep(0.01)
    else:
        import fcntl
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(handle, mode if wait else mode | fcntl.LOCK_NB)


def sync_file(path):
    # Windows FlushFileBuffers needs write access, including on readback.
    with path.open('r+b' if os.name == 'nt' else 'rb') as stream:
        os.fsync(stream.fileno())


def checked(path):
    """lstat accepting neither a symlink nor a Windows junction/mount point."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_reparse_tag', 0) & 0x20000000:
        raise OSError('redirected Life source')
    return info


def _unchanged(first, last):
    # CPython Windows st_ctime_ns can represent birth on a path stat but
    # change time on a handle stat. Never compare those different clocks.
    return (os.path.samestat(first, last) and first.st_size == last.st_size
            and first.st_mtime_ns == last.st_mtime_ns
            and getattr(first, 'st_birthtime_ns', None) == getattr(last, 'st_birthtime_ns', None))


@contextmanager
def windows_source(root, relative):
    """Local edition: check all components and the opened object before reading.

    Compare identities again before returning; do not assume Windows supports
    openat. The application data root itself may have been relocated by its
    owner; callers pass the resolved, trusted root.
    """
    path = root
    rel = Path(relative)
    if not rel.parts or rel.anchor or '..' in rel.parts or ':' in str(rel):
        raise OSError('invalid Life locator')
    for component in rel.parts:
        path = path / component
        info = checked(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError('not a single regular Life source')
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        if (not _unchanged(info, before) or before.st_nlink != 1
                or path.resolve(strict=True) != path):
            raise OSError('Life source changed before read')
        yield stream
        after = os.fstat(stream.fileno())
        named = checked(path)
        if (not _unchanged(before, after) or before.st_ctime_ns != after.st_ctime_ns
                or not _unchanged(info, named) or info.st_ctime_ns != named.st_ctime_ns
                or named.st_nlink != 1 or path.resolve(strict=True) != path):
            raise OSError('Life source changed during read')


@contextmanager
def discovery_directory(path):
    """Use retention's pinned openat on POSIX. On Windows return a checked
    local directory name, never a descriptor passed as a Windows dir_fd.
    Verify *all* ancestors and the opened directory identity again on exit.
    """
    if os.name != 'nt':
        from run_retention import _discovery_directory
        with _discovery_directory(path) as fd:
            yield fd
        return
    path = Path(path).absolute()
    if '..' in path.parts or any(':' in part for part in path.parts[1:]):
        raise ValueError('invalid discovery path')
    items = []
    for current in [*reversed(path.parents), path]:
        info = checked(current)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError('not a run directory')
        items.append((current, info))
    yield path
    if any(not os.path.samestat(info, checked(current)) for current, info in items):
        raise OSError('run directory changed')


@contextmanager
def offline_input(root, rel):
    if os.name == 'nt':
        with windows_source(root, rel) as stream:
            yield stream
    else:
        with os.fdopen(os.open(root / rel, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            yield stream
