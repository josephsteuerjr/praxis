"""Retire the exact previous Windows ZIP after a live, successful handoff.

No discovery or recovery by name. Only a stock distribution qualifies, even
when the owner chose clean code. The old program is not a trusted file list:
walk it independently and never turn a manifest name into an unlink target.
File removal is not a transaction: a conflict after the first deletion can
leave part of the old distribution, but must not sweep new or edited files.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import re
import stat
import struct

from . import legacy_desktop as legacy, program_state
from .first_start import plain
from .windows_paths import reserved, wide


if os.name == 'nt':
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    _api = c.WinDLL('kernel32', use_last_error=True)
    _api.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    _api.CreateFileW.restype = w.HANDLE
    _api.GetFileInformationByHandleEx.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    _api.SetFileInformationByHandle.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    _api.CloseHandle.argtypes = [w.HANDLE]


def _generation(info, directory):
    if (not info.st_ino or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise ValueError('Linked or special program entry')
    return (info.st_dev, info.st_ino) if directory else (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def identity(old):
    """Return root ID and (generation, SHA256) of metadata and file list."""
    try:
        old = plain(old)
        result = [_generation(old.lstat(), True)]
        for path in (old/'python-app.json', old/legacy.INVENTORY):
            before = _generation(path.lstat(), False)
            result.append((before, legacy._digest(path)))
            if _generation(path.lstat(), False) != before:
                return None
        return tuple(result)
    except (OSError, ValueError, RuntimeError):
        return None


def _inventory(old, before):
    documents = []
    for path, (generation, digest) in zip((old/'python-app.json', old/legacy.INVENTORY), before[1:], strict=True):
        if _generation(path.lstat(), False) != generation:
            raise ValueError('Previous package was replaced')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Previous package changed')
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('Invalid package document')
        documents.append(value)
    meta, manifest = documents
    version = meta.get('version')
    files = manifest.get('files')
    named = program_state._WRAPPER.fullmatch(old.name)
    if (meta.get('format') != 'helene-python-app.v1' or meta.get('target') != 'windows-x86_64'
            or 'portable_seed' in meta or not re.fullmatch(r'4\.\d+\.\d+', version)
            or (old.name != 'Helene' and (not named or named[1] != version))
            or manifest.get('format') != 'helene-python-program-files.v1'
            or manifest.get('version') != version or not isinstance(files, dict)
            or files.get('python-app.json') != before[1][1]
            or not {'helene.exe', 'runtime/pythonw.exe', 'app/windows_start.py', 'app/python_app.py',
                    'tree/agent.py', 'source-update-baseline.json', 'code-upstream.json', 'app-upstream.json'} <= files.keys()):
        raise ValueError('Unrecognized previous desktop package')
    # The release pin covers this complete list including tree/ and app/;
    # only the list itself needs an out-of-band digest.
    if legacy.INVENTORY in files or not all(isinstance(digest, str) for digest in files.values()):
        raise ValueError('Invalid distribution inventory')
    files[legacy.INVENTORY] = before[2][1]
    return version, files


def _scan(old, files):
    """Reject unreadable entries, additional files and even unknown empty directories."""
    directories = {old: _generation(old.lstat(), True)}
    entries = {}
    def visit(folder):
        children = list(folder.iterdir())
        if not children:
            raise ValueError('Unknown empty directory')
        for path in children:
            info = path.lstat()
            if info.st_dev != directories[old][0] or reserved(path.name):
                raise ValueError('Unsafe program entry')
            if stat.S_ISDIR(info.st_mode):
                directories[path] = _generation(info, True)
                visit(path)
            else:
                name = path.relative_to(old).as_posix()
                if name not in files:
                    raise ValueError('Additional file')
                entries[path] = (_generation(info, False), files[name])
    visit(old)
    if len(entries) != len(files):
        raise ValueError('Incomplete package')
    return directories, entries


def _streams(handle, directory):
    # FileStreamInfo: offset, name length in bytes, two LARGE_INTEGERs, name.
    # Explorer propagates the download's Mark of the Web on extraction.
    buffer = c.create_string_buffer(1024)
    if not _api.GetFileInformationByHandleEx(handle, 7, buffer, len(buffer)):
        error = c.get_last_error()
        if directory and error == 38:  # ERROR_HANDLE_EOF: no data streams
            return
        raise c.WinError(error)
    offset = 0
    while True:
        step, length = struct.unpack_from('<II', buffer, offset)
        name = buffer[offset+24:offset+24+length].decode('utf-16-le')
        if name not in ('::$DATA', ':Zone.Identifier:$DATA'):
            raise ValueError('Additional data stream')
        if not step:
            return
        offset += step


def _open(path):
    # GENERIC_READ | DELETE, FILE_SHARE_READ, OPEN_EXISTING,
    # FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    handle = _api.CreateFileW(wide(path), 0x80010000, 1, None, 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    return handle


def _dispose(handle):
    # FileDispositionInfo refuses nonempty directories. No path-based fallback.
    delete = c.c_ubyte(1)
    if not _api.SetFileInformationByHandle(handle, 4, c.byref(delete), c.sizeof(delete)):
        raise c.WinError(c.get_last_error())


@contextmanager
def _pinned(directories):
    # Open parents first. OPEN_REPARSE_POINT protects only a final component;
    # deny rename on every directory until all its children have been removed.
    handles = []
    try:
        for path, generation in directories.items():
            handle = _open(path)
            handles.append(handle)
            if _generation(path.lstat(), True) != generation:
                raise ValueError('Program directory was replaced')
            _streams(handle, True)
        yield handles
    finally:
        for handle in reversed(handles):
            _api.CloseHandle(handle)


def _remove_directories(handles):
    while handles:
        _streams(handles[-1], True)
        _dispose(handles[-1])
        _api.CloseHandle(handles.pop())


def _check(path, generation, digest, *, remove=False):
    """Hash and delete via the SAME non-write/non-delete-shared Win32 handle."""
    handle = _open(path)
    fd = None
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        info = os.fstat(fd)
        if _generation(info, False) != generation or info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
            raise ValueError('Program entry was replaced or protected')
        with open(fd, 'rb', closefd=False) as reader:
            if hashlib.file_digest(reader, 'sha256').hexdigest() != digest:
                raise ValueError('Program file changed')
        _streams(handle, False)
        if remove:
            _dispose(handle)
    finally:
        if fd is None:
            _api.CloseHandle(handle)
        else:
            os.close(fd)  # The descriptor owns the handle.


def retire(old, new, *, expected=None, expected_manifest=None, stopped=None):
    """Require both pre-launch identity and an independent release manifest pin."""
    from . import migration_lifecycle, portable_update
    def kept(reason):
        return {'old_folder_removed': False, 'reason': reason}
    if os.name != 'nt':
        return kept('not_supported')
    removing = False
    try:
        old, new = plain(old), plain(new)
        before = identity(old)
        if (not before or before != expected or before[2][1] != expected_manifest
                or not portable_update.selected(old, new)):
            return kept('unconfirmed')
        version, files = _inventory(old, before)
        wrapper = program_state.release_wrapper_id(old)
        directories, entries = _scan(old, files)
        with _pinned(directories) as handles:
            legacy._batches(entries, lambda path: _check(path, *entries[path]))
            migration_lifecycle.quiescent(old)
            if (identity(old) != before or not portable_update.selected(old, new)
                    or _scan(old, files) != (directories, entries)):
                return kept('unconfirmed')
            if stopped and stopped():
                return kept('stopped')
            removing = True
            legacy._batches(entries, lambda path: _check(path, *entries[path], remove=True))
            _remove_directories(handles)
        if os.path.lexists(old):
            return kept('cleanup_incomplete')
        if wrapper and program_state._WRAPPER.fullmatch(old.parent.name)[1] == version:
            try:
                with _pinned({old.parent: tuple(wrapper)}) as handles:
                    _remove_directories(handles)
            except (OSError, ValueError):
                pass  # The package is gone; a nonempty or changed wrapper stays.
        return {'old_folder_removed': True, 'reason': ''}
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, struct.error):
        return kept('cleanup_incomplete' if removing else 'changed_or_unavailable')
