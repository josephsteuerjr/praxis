"""A single writer per destination, with restartable, digest-bound downloads."""
from __future__ import annotations

import hashlib
import http.client
import os
import re
import stat
import threading
import time
import urllib.error
import urllib.request
import uuid

from .phone_tunnel.platform_support import (
    FileLockBusy, acquire_file_lock, path_is_link_or_reparse, release_file_lock,
)
from .update_io import count as count_read

_LIMIT = 8_000_000_000
_CHUNK = 262144
_LIVE = {}
_GUARD = threading.Lock()


def _report(progress, target, size, total, **extra):
    if progress:
        progress(dict(stage='downloading', asset=target.name, bytes=size,
                      total_bytes=total, **extra))


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _paths(target, expected):
    identity = hashlib.sha256(os.path.normcase(target.name).encode()).hexdigest()[:24]
    part = target.parent / f'.download-{identity}-{expected or uuid.uuid4().hex}.part'
    return target.parent / f'.download-{identity}.lock', part


def _extent(part):
    try:
        info = part.lstat()
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path_is_link_or_reparse(part):
        raise ValueError('Unsafe update partial')
    # Windows may not publish the current size in directory metadata until close.
    with part.open('rb') as src:
        return src.seek(0, os.SEEK_END)


def partial_size(target, expected):
    """Observe only the same digest-bound prefix a new transfer could resume."""
    if not isinstance(expected, str) or not re.fullmatch('[a-fA-F0-9]{64}', expected):
        return None
    if target.exists() or path_is_link_or_reparse(target):
        return None
    _, part = _paths(target, expected.lower())
    size = _extent(part)
    return size if 0 < size <= _LIMIT else None


def _check_cancelled(progress):
    check = getattr(progress, 'check_cancelled', None)
    if check:
        check()


def _lock(lock, part, target, progress):
    while True:
        _check_cancelled(progress)
        try:
            return acquire_file_lock(lock, timeout_sec=.4)
        except FileLockBusy:
            # Observers never acquire the stream or contribute duplicate read counts.
            with _GUARD:
                current = _LIVE.get(part)
            if current is None:
                try:
                    current = (_extent(part), None)
                except (FileNotFoundError, PermissionError, ValueError):
                    current = (0, None)  # writer may be publishing or resetting
            _report(progress, target, *current, waiting=True)


class _Interrupted(OSError):
    pass


def _response(http, url, offset):
    if not offset:
        return http.open(url, timeout=120), 0
    request = urllib.request.Request(url, headers={
        'Range': f'bytes={offset}-', 'Accept-Encoding': 'identity'})
    try:
        response = http.open(request, timeout=120)
    except urllib.error.HTTPError as error:
        if error.code not in (400, 416):
            raise
        error.close()
        return http.open(url, timeout=120), 0
    if getattr(response, 'status', 200) == 200:
        return response, 0
    return response, offset


def _span(response, start):
    status = getattr(response, 'status', 200)
    length = response.headers.get('Content-Length')
    size = int(length) if length and length.isdecimal() else None
    limit = response.headers.get('Content-Range')
    if status == 206:
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', limit or '', re.I)
        if not match:
            raise ValueError('Invalid update Content-Range')
        first, last, total = map(int, match.groups())
        if (first != start or not first <= last < total or
                (size is not None and size != last + 1 - first)):
            raise ValueError('Inconsistent update Content-Range')
        return total, last + 1
    if status != 200 or start or limit:
        raise ValueError('Unexpected update response')
    return size, size


def _write(part, start):
    # Never truncate a foreign object at the deterministic resume path.
    fd = os.open(part, os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0) |
                 getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or path_is_link_or_reparse(part) or not os.path.samestat(opened, part.stat())):
            raise ValueError('Unsafe update partial')
        if start and opened.st_size != start:
            raise ValueError('Update partial changed during resume')
        if not start:
            os.ftruncate(fd, 0)
        os.lseek(fd, start, os.SEEK_SET)
        return os.fdopen(fd, 'r+b')
    except BaseException:
        os.close(fd)
        raise


def _receive(http, url, part, target, offset, progress):
    response, start = _response(http, url, offset)
    with response:
        _check_cancelled(progress)
        total, end = _span(response, start)
        if total is not None and total > _LIMIT:
            raise ValueError('Update archive exceeds 8 GB')
        size, reported = start, 0.0
        with _write(part, start) as output:
            while True:
                _check_cancelled(progress)
                try:
                    block = response.read(_CHUNK)
                except (OSError, http.client.HTTPException) as exc:
                    raise _Interrupted(str(exc)) from exc
                if not block:
                    break
                size += len(block)
                if size > _LIMIT or (end is not None and size > end):
                    raise ValueError('Update response exceeds declared size')
                output.write(block)
                count_read(progress, 'download', len(block))
                if time.monotonic() - reported >= .2:
                    with _GUARD:
                        _LIVE[part] = (size, total)
                    _report(progress, target, size, total, waiting=False, resumed=bool(start))
                    reported = time.monotonic()
    _report(progress, target, size, total, waiting=False, resumed=bool(start))
    if total is not None and size != total:
        raise _Interrupted('Incomplete update download')
    return start


def download(http_factory, url, target, expected, progress):
    lock, part = _paths(target, expected)
    fd = _lock(lock, part, target, progress)
    try:
        if path_is_link_or_reparse(target):
            raise ValueError('Unsafe update destination')
        if target.exists():
            if not expected or _digest(target) != expected:
                raise FileExistsError('Existing download differs or has no published hash; retained: '+str(target))
            size = target.stat().st_size
            _report(progress, target, size, size, reused=True, waiting=False)
            return dict(path=str(target), bytes=size, sha256=expected, sha_ok=True, reused=True)

        http = None
        restarted = False
        retries = 0
        while True:
            _check_cancelled(progress)
            offset = _extent(part)
            if offset > _LIMIT:
                raise ValueError('Update archive exceeds 8 GB')
            if offset and expected and _digest(part) == expected:
                actual = expected  # interrupted after the last byte, before publication
                _report(progress, target, offset, offset, resumed=True, waiting=False)
                break
            if http is None:
                http = http_factory()
            _check_cancelled(progress)
            try:
                resumed = _receive(http, url, part, target, offset, progress)
            except _Interrupted:
                if not expected or retries >= 2:
                    raise
                retries += 1
                time.sleep(.25 * retries)
                continue
            actual = _digest(part)
            if not expected or actual == expected:
                break
            # Only discard a proven bad partial. A corrupt prefix gets one clean fetch.
            part.unlink()
            if not resumed or restarted:
                raise ValueError('Update SHA256 differs')
            restarted = True

        _check_cancelled(progress)
        size = part.stat().st_size
        try:
            os.link(part, target)
        except FileExistsError:
            if not expected or path_is_link_or_reparse(target) or _digest(target) != expected:
                raise
        part.unlink()
        return dict(path=str(target), bytes=size, sha256=actual, sha_ok=True if expected else None)
    finally:
        with _GUARD:
            _LIVE.pop(part, None)
        release_file_lock(fd)
        if not expected:
            part.unlink(missing_ok=True)
