"""Durable server-side execution spine for Praxis runs.

One run owns a human-readable directory under ``memory/runs/YYYY-MM``::

    manifest.json
    context.md
    events.jsonl
    results/
    artifacts/
    RECAP.md

The manifest is replaced atomically.  Events are append-only, full tool results
are externalised before an inline slice is returned, and recovery never guesses
that an interrupted side effect did or did not happen.  This module contains no
LLM and no Telegram lifecycle code; those layers bind :class:`RunContext` and
drive the state machine explicitly.
"""

from __future__ import annotations

import base64
import io
import contextlib
import datetime as dt
import hashlib
import hmac
import marshal
import sys
import itertools
import json
import os
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator

from process_liveness import is_process_alive
from run_context import RUN_STATUSES, RunContext
from run_retention import (ArchiveLocator, ContractError, EvidenceNotFound,
                           read_evidence_bytes, safe_evidence_stream,
                           MAX_ARCHIVE_OBJECT_SIZE)


SCHEMA = "praxis.run.v1"
EVENT_SCHEMA = "praxis.run.event.v1"
RESULT_SCHEMA = "praxis.result-ref.v1"
ARTIFACT_SCHEMA = "praxis.artifact-ref.v1"
STATUS_SCHEMA = "praxis.run.status.v1"
LISTING_SCHEMA = "praxis.run.listing.v1"

TERMINAL_STATUSES = frozenset({"done", "cancelled", "failed"})
# These are the statuses surfaced by the Praxis owner UI's attention filter.
# ``failed`` is terminal but must not disappear behind a recent-history limit.
ATTENTION_STATUSES = frozenset({"paused", "blocked", "in_doubt", "failed"})
NONTERMINAL_STATUSES = frozenset(RUN_STATUSES).difference(TERMINAL_STATUSES)
TOOL_OUTCOME_KINDS = frozenset({
    "tool_result", "tool_completed", "tool_failed", "tool_reconciled",
    # Отказ маршрута навсегда — терминальный исход доставки файла, а не пауза:
    # этот же вид пишется с call_id delivery-media:*, и пока его не было в
    # исходах, вызов висел outstanding вечно, прогон оставался blocked, а
    # свести его было нечем (resolve_in_doubt требует in_doubt). Доказано
    # двумя живыми зомби: run-20260803… (786 отказов) и run-20260805… .
    "telegram_media_permanently_refused",
})
TOOL_RESOLUTION_OUTCOMES = frozenset({"completed", "failed", "not_applied"})
# Сколько смен статуса подряд в хвосте журнала считаем качелями «recover -> resume -> recover».
# Три полных оборота: одиночный рестарт даёт одну-две смены, а не шесть.
RECOVERY_FLAP_LIMIT = int(os.getenv("PRAXIS_RECOVERY_FLAP_LIMIT", "6") or 6)
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_TRANSITIONS = {
    "pending": frozenset({"running", "cancelled", "failed"}),
    "running": frozenset({"paused", "blocked", "in_doubt", "done", "cancelled", "failed"}),
    "paused": frozenset({"running", "blocked", "cancelled", "failed"}),
    "blocked": frozenset({"running", "paused", "cancelled", "failed"}),
    # An uncertain effect may only become paused through ``resolve_in_doubt``.
    # A provably clean legacy trap may become failed through the separately
    # audited ``recover_clean_in_doubt`` control operation. Generic transition()
    # rejects every attempt to leave in_doubt. The offline linked-read control
    # commits one compound WAL record, never a resumable intermediate state.
    "in_doubt": frozenset({"paused", "failed"}),
    "done": frozenset(),
    "cancelled": frozenset(),
    "failed": frozenset(),
}

PromotionHook = Callable[[RunContext, Path, dict], str | dict | None]


def result_for_model(ref: dict) -> str:
    inline = dict(ref.get("inline") or {})
    head = str(inline.get("head") or "")
    tail = str(inline.get("tail") or "")
    marker = (
        f"[ResultRef run={ref.get('run_id')} id={ref.get('result_id')} "
        f"path={ref.get('path')} sha256={ref.get('sha256')} size={ref.get('size')} "
        f"lines={ref.get('line_count')}; use read_run_result for another cursor]"
    )
    if not inline.get("truncated"):
        return head + ("\n" + marker if marker else "")
    omitted = int(inline.get("omitted_chars") or 0)
    return f"{head}\n\n[… {omitted} chars externalized …]\n\n{tail}\n\n{marker}"


# Advisory file locks provide the cross-process exclusion.  They are released
# by the kernel when a process dies, so recovery never has to unlink a path
# which another waiter may already have acquired.  A striped local guard is
# still required: POSIX and Windows differ in how byte/file locks owned by two
# descriptors in the *same* process interact, and separate RunManager
# instances must have identical semantics on both platforms.
_RUN_LOCK_GUARDS = tuple(threading.Lock() for _ in range(257))


class RunError(RuntimeError):
    pass


class RunNotFound(RunError):
    pass


class _HotResultAbsent(RunNotFound):
    """The requested hot body is unambiguously absent and may use cold fallback."""

    def __init__(self, message: str, ref: dict | None = None) -> None:
        self.ref = dict(ref or {})
        super().__init__(message)


class ArchivedResultUnavailable(RunNotFound):
    """A result has a valid durable archive address, but no readable object here."""

    def __init__(self, locator: ArchiveLocator, reason: str) -> None:
        self.locator = locator.to_dict()
        self.reason = str(reason)
        rendered = json.dumps(self.locator, ensure_ascii=True, sort_keys=True)
        super().__init__(f"archived result unavailable ({self.reason}); locator={rendered}")


class RunConflict(RunError):
    pass


class InvalidTransition(RunError):
    pass


def manifest_paths(root: Path, run_id: str) -> list[Path]:
    """Find exact manifest entries across buckets, including broken duplicates."""
    if not run_id or run_id in {'.', '..'} or not _SAFE_ID.fullmatch(run_id):
        return []
    # A full Path.glob pattern can enumerate every run in each bucket on 3.12.
    # Imported IDs need not encode a date, so probe one exact child per bucket.
    paths = []
    for bucket in root.glob('*/'):
        path = bucket / run_id / 'manifest.json'
        if os.path.lexists(path):
            paths.append(path)
    return paths


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _chmod(path, 0o700)


def _atomic_bytes(path: Path, payload: bytes, mode: int = 0o600) -> None:
    _ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp), flags, mode)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short atomic write")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    _chmod(tmp, mode)
    try:
        os.replace(tmp, path)
        _chmod(path, mode)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


# Installed only by an opted-in runner. No imports, SQL or evidence reads on
# behalf of its activity catalogue here; the manifest is itself the durable hint.
_activity_notice: Callable[[Path], None] | None = None


def _atomic_json(path: Path, data: dict) -> None:
    raw = (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_bytes(path, raw)
    # A recap, promotion or crash-tail replay
    # can replace an already terminal manifest. Never gate a run on its hint.
    if os.name != 'posix' or path.name != 'manifest.json' or data.get('status') not in ('done', 'failed'):
        return
    notice = _activity_notice
    if notice is not None:
        try:
            notice(path)
        except Exception:
            import logging
            logging.getLogger(__name__).warning('Activity hint lost; periodic reconciliation will retry')
    if os.path.lexists(path.parent.parent.parent.parent / '.state' / 'forks-run-watch'):
        try:
            from forks_run_review import note_closed
            note_closed(path, data)
        except Exception:
            import logging
            logging.getLogger(__name__).warning('Run discovery hint lost; reconcile with inventory --all')


def _append_jsonl(path: Path, row: dict) -> None:
    _ensure_dir(path.parent)
    payload = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    # A process can die inside its final append.  Appending straight after an
    # unterminated fragment would hide the next (possibly safety-critical)
    # tool_started event inside one invalid line. Preserve the fragment as
    # evidence, then restore the last complete JSONL boundary before writing.
    try:
        with path.open("r+b") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if size:
                stream.seek(-1, os.SEEK_END)
                terminated = stream.read(1) == b"\n"
                if not terminated:
                    # Find the last complete boundary in bounded reverse
                    # chunks; never load a long-lived run log as one blob.
                    cursor = size
                    boundary = 0
                    while cursor > 0:
                        take = min(cursor, 65536)
                        cursor -= take
                        stream.seek(cursor)
                        block = stream.read(take)
                        index = block.rfind(b"\n")
                        if index >= 0:
                            boundary = cursor + index + 1
                            break
                    stream.seek(boundary)
                    orphan = stream.read(size - boundary)
                    if orphan:
                        _atomic_bytes(
                            path.parent / f"events.corrupt-tail-{uuid.uuid4().hex[:12]}.bin",
                            orphan,
                        )
                    stream.truncate(boundary)
                    stream.flush()
                    os.fsync(stream.fileno())
    except FileNotFoundError:
        pass
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(path), flags, 0o600)
    try:
        # One os.write under O_APPEND keeps a short JSON event indivisible across processes.
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError(f"short append: {written}/{len(payload)} bytes")
        os.fsync(fd)
    finally:
        os.close(fd)
    _chmod(path, 0o600)


@dataclass(frozen=True)
class _ManifestSnapshot(os.PathLike):
    """Parse precisely the bytes fingerprinted by the unlocked scanner."""
    path: Path
    data: bytes

    def __fspath__(self):
        return os.fspath(self.path)

    def __str__(self):
        return str(self.path)


def _read_json(path: Path | _ManifestSnapshot) -> dict:
    try:
        if isinstance(path, _ManifestSnapshot):
            data = _strict_json_loads(path.data.decode("utf-8"))
        else:
            data = _strict_json_loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RunNotFound(str(path)) from exc
    except (TypeError, ValueError, RecursionError) as exc:
        raise RunError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RunError(f"expected object in {path}")
    return data


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-JSON constant: {value}")


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _strict_json_loads(value: str | bytes) -> Any:
    """Decode RFC JSON for security-sensitive durable evidence only."""
    return json.loads(value, object_pairs_hook=_unique_json_object,
                      parse_constant=_reject_json_constant)


def _read_json_strict(path: Path) -> dict:
    try:
        data = _strict_json_loads(read_evidence_bytes(path))
    except OSError as exc:
        raise RunNotFound(str(path)) from exc
    except ContractError as exc:
        raise RunError(f"cannot safely read strict JSON in {path}: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise RunError(f"invalid strict JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RunError(f"expected object in {path}")
    return data


def _configured_root(path: str | Path, *, name: str) -> Path:
    """Canonicalize a configured root only after rejecting symlink components."""
    candidate = Path(path).absolute()
    current = Path(candidate.anchor)
    for component in candidate.parts[1:]:
        if component == "..":
            current = current.parent
            continue
        current = current / component
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            # A not-yet-created suffix is compatible with Path.resolve(strict=False).
            continue
        except OSError as exc:
            raise RunError(
                f"cannot safely validate configured {name} component {current}: {exc}"
            ) from exc
        if stat.S_ISLNK(info.st_mode):
            raise RunError(f"configured {name} contains symlink component: {current}")
    return Path(os.path.normpath(candidate))


_SAFE_ARCHIVE_OPENAT_SUPPORTED = (
    os.name == "posix"
    and all(getattr(os, flag, None) is not None
            for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"))
)


def _read_json_strict_nofollow(directory: Path, name: str, *,
                               trusted_root: Path | None = None) -> dict:
    """Read one JSON object through a descriptor-confined, no-follow path."""
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        raise RunError(f"invalid strict JSON filename: {name!r}")
    if not _SAFE_ARCHIVE_OPENAT_SUPPORTED:
        raise RunError("safe archive locator reads are unsupported on this platform")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        directory_flags |= os.O_CLOEXEC
        file_flags |= os.O_CLOEXEC
    if hasattr(os, "O_BINARY"):
        file_flags |= os.O_BINARY
    directory_fds: list[int] = []
    file_fd: int | None = None
    display = directory / name
    try:
        anchor = Path(trusted_root if trusted_root is not None else directory).absolute()
        target = Path(directory).absolute()
        try:
            target.relative_to(anchor)
        except ValueError as exc:
            raise RunError(f"strict JSON parent escaped trusted root: {directory}") from exc
        # The trusted root is a lexical containment boundary, not a safe
        # pre-opened anchor: its ancestors may themselves be symlinks.
        # Walk from the filesystem root without resolving away any component.
        parts = target.parts
        if ".." in anchor.parts or ".." in parts:
            raise RunError("strict JSON path must not contain parent traversal")
        directory_fd = os.open(parts[0], directory_flags)
        directory_fds.append(directory_fd)
        for component in parts[1:]:
            child = os.open(component, directory_flags, dir_fd=directory_fd)
            directory_fds.append(child)
            directory_fd = child
        file_fd = os.open(name, file_flags, dir_fd=directory_fd)
        opened_file = os.fstat(file_fd)
        if not stat.S_ISREG(opened_file.st_mode) or opened_file.st_nlink != 1:
            raise RunError(f"strict JSON is not a single regular file: {display}")
        with os.fdopen(file_fd, "r", encoding="utf-8") as handle:
            file_fd = None
            data = _strict_json_loads(handle.read())
    except FileNotFoundError as exc:
        raise RunNotFound(str(display)) from exc
    except RunError:
        raise
    except (OSError, NotImplementedError) as exc:
        raise RunError(f"cannot safely read strict JSON in {display}: {exc}") from exc
    except (TypeError, ValueError, UnicodeError) as exc:
        raise RunError(f"invalid strict JSON in {display}: {exc}") from exc
    finally:
        if file_fd is not None:
            os.close(file_fd)
        for directory_fd in reversed(directory_fds):
            os.close(directory_fd)
    if not isinstance(data, dict):
        raise RunError(f"expected object in {display}")
    return data


def _owner_alive(pid: int) -> bool:
    return is_process_alive(pid)


def _run_lock_guard(path: Path) -> threading.Lock:
    identity = os.path.normcase(os.path.abspath(str(path)))
    digest = hashlib.sha256(identity.encode("utf-8", "surrogatepass")).digest()
    return _RUN_LOCK_GUARDS[int.from_bytes(digest[:4], "big") % len(_RUN_LOCK_GUARDS)]


def _try_advisory_lock(fd: int) -> bool:
    """Try one exclusive kernel-managed lock without blocking."""

    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _release_advisory_lock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _slug(value: str, fallback: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "")).strip("-.")[:80]
    return clean or fallback


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _linked_read_closed(row: dict, start: dict) -> bool:
    # Validate the immutable receipt at replay without consulting a linked
    # card which can legitimately have advanced since the operator's CAS.
    def digest(value):
        return _sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())

    evidence = row.get("evidence")
    return (row.get("from_status") == "in_doubt" and row.get("to_status") == "done"
            and row.get("tool") == start.get("tool") == "coding_session" and start.get("args") == {"action": "list"}
            and re.fullmatch(r"hand-[0-9a-f]{64}", str(row.get("call_id")))
            and row.get("outcome") == "unknown" and row.get("replay") is False
            and row.get("read_start_sha256") == digest(start) and isinstance(evidence, dict)
            and evidence.get("schema") == "praxis.linked-read.v1" and evidence.get("run_id") == row.get("run_id")
            and evidence.get("call_id") == row.get("call_id") and row.get("fingerprint") == digest(evidence))


def _check_read_deadline(deadline_monotonic: float | None, phase: str) -> None:
    if (deadline_monotonic is not None
            and time.monotonic() > float(deadline_monotonic)):
        raise RunError(f"{phase} planning-time budget exceeded")


def _file_sha256(path: Path, *, deadline_monotonic: float | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            _check_read_deadline(deadline_monotonic, "file evidence")
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    _check_read_deadline(deadline_monotonic, "file evidence")
    return digest.hexdigest()


def _stage_file_copy(directory: Path, source: Path) -> tuple[Path, str, int]:
    """Copy one regular file to a private stage while hashing it incrementally."""
    _ensure_dir(directory)
    stage = directory / f".artifact.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(stage), flags, 0o600)
    digest = hashlib.sha256()
    size = 0
    try:
        with source.open("rb") as input_stream, os.fdopen(fd, "wb", closefd=True) as output:
            fd = -1
            before = os.fstat(input_stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise RunConflict("artifact source is not a regular file")
            while True:
                chunk = input_stream.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            output.flush()
            os.fsync(output.fileno())
            after = os.fstat(input_stream.fileno())
        observed = source.stat()
        signature = lambda row: (
            row.st_dev, row.st_ino, row.st_size,
            getattr(row, "st_mtime_ns", int(row.st_mtime * 1_000_000_000)),
        )
        if signature(before) != signature(after) or signature(after) != signature(observed):
            raise RunConflict("artifact source changed while it was copied")
        _chmod(stage, 0o600)
        return stage, digest.hexdigest(), size
    except Exception:
        try:
            stage.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if fd >= 0:
            os.close(fd)


def _relative(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


# Reuse only the answer to "does this exact byte stream have a contiguous
# cursor ending at N?". Never persist terminality, replay plans or run IDs.
# The HMAC binds the path, cursor, full WAL, loaded validator and Python build.
try:
    _WAL_ABI = hashlib.sha256(sys.version.encode() + marshal.dumps(sys._getframe().f_code)).digest()
except Exception:
    _WAL_ABI = None

_WAL_SNAPSHOT_MAX = 24 * 1024 * 1024
_WAL_TAG_LIMIT = 100_000


def _wal_validator():
    return _WAL_ABI, getattr(sys, "get_int_max_str_digits", lambda: -1)()


@dataclass(frozen=True)
class _TerminalContent:
    path: Path
    manifest: bytes
    wal: bytes
    cursor: int
    reversible: bool
    tag: bytes | None
    validator: tuple[bytes | None, int]


@dataclass
class _StreamingWal:
    stream: Any
    digest: Any
    size: int


@contextlib.contextmanager
def _scan_file(path, signature):
    """Open both inputs without awaiting a FIFO or following a swapped leaf."""
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOCTTY", 0))
    fd = os.open(path, flags)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode)
                or (before.st_size, before.st_ino, before.st_dev) != signature[1:4]):
            raise RunError("unstable run file")
        with os.fdopen(fd, "rb") as stream:
            fd = None
            yield stream
            after = os.fstat(stream.fileno())
            if ((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise RunError("run file changed during inspection")
    finally:
        if fd is not None:
            os.close(fd)


def _reverse_blocks(stream, size, digest=None):
    """Fixed-size blocks from EOF. Hash exactly the chunks seen by strict replay."""
    while size:
        take = min(size, 65536)
        size -= take
        stream.seek(size)
        chunk = stream.read(take)
        if len(chunk) != take:
            raise RunError("short WAL read")
        if digest is not None:
            digest.update(chunk)
        yield chunk


def _reverse_lines(chunks, limit):
    """Complete rows only. Join a spanning row once, including its first fragment."""
    parts = []
    length = 0
    tail = True
    for block in chunks:
        pieces = block.split(b"\n")
        for i in range(len(pieces) - 1, -1, -1):
            part = pieces[i]
            length += len(part)
            if limit is not None and length > limit:
                raise RunError("event too large for unlocked inspection")
            if part:
                parts.append(part)
            if i:
                # After the last newline there is either EOF or an unfinished row.
                if not tail:
                    yield b"".join(reversed(parts))
                tail = False
                parts.clear()
                length = 0
    if not tail:
        yield b"".join(reversed(parts))


class _WalProofs:
    def __init__(self, base: Path, key: bytes, previous: set[bytes]):
        self.path = base / "tags"
        self.key = key
        self.previous = previous
        self.checked: set[bytes] = set()
        self.hits = 0

    @classmethod
    def load(cls):
        if _WAL_ABI is None or os.name != "posix" or os.getenv("PRAXIS_VERIFIED_WAL", "1") != "1":
            return None
        try:
            from memory_provenance import _private_bytes, _write_private
            home = Path.home()
            base = home / ".praxis-verified-wals"
            for directory in (home, base):
                if directory == base:
                    base.mkdir(mode=0o700, exist_ok=True)
                info = directory.lstat()
                if (not directory.is_absolute() or not stat.S_ISDIR(info.st_mode)
                        or info.st_uid != os.geteuid() or info.st_mode & 0o022):
                    return None
            try:
                key = _private_bytes(base / "key")
            except FileNotFoundError:
                _write_private(base / "key", os.urandom(32), create=True)
                key = _private_bytes(base / "key")
            try:
                fd = os.open(base / "tags", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            except FileNotFoundError:
                return cls(base, key, set())
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o077 or info.st_nlink != 1):
                    return None
                data = stream.read(32 * _WAL_TAG_LIMIT + 1)
            if len(data) % 32:
                data = b""
            return cls(base, key, {data[i:i+32] for i in range(0, len(data), 32)})
        except (OSError, ValueError, RuntimeError, ImportError):
            return None

    def tag(self, path: Path, digest: bytes, expected: int, validator) -> bytes:
        abi, digits = validator
        message = (abi + hashlib.sha256(os.fsencode(path)).digest()
                   + digest + f"{digits}/{expected}".encode())
        return hmac.digest(self.key, message, "sha256")

    def remember(self, tag: bytes) -> None:
        if len(self.checked) < _WAL_TAG_LIMIT:
            self.checked.add(tag)
        if tag in self.previous:
            self.hits += 1

    def save(self):
        if self.checked != self.previous:
            from memory_provenance import _write_private
            _write_private(self.path, b"".join(self.checked))


class RunManager:
    """Create, journal, recover and close durable runs."""

    def __init__(self, base: str | Path | None = None, *,
                 promotion_hook: PromotionHook | None = None,
                 archive_root: str | Path | None = None) -> None:
        configured_base = base or os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent
        self.base = _configured_root(configured_base, name="base")
        self.root = self.base / "memory" / "runs"
        configured_archive = archive_root or os.environ.get("PRAXIS_RUN_ARCHIVE_ROOT")
        self.archive_root = (_configured_root(configured_archive, name="archive root")
                             if configured_archive else None)
        self.promotion_hook = promotion_hook
        self._thread_lock = threading.RLock()
        self._paths: dict[str, Path] = {}
        # Прогоны, признанные терминальными (см. live_run_ids). Терминальность
        # обычно поглощающая. Guard-owned cancelled — узкое исключение: другой
        # процесс может явно reopen-нуть его, поэтому рядом держим подпись файла.
        self._settled: set[str] = set()
        # Only irreversible terminals may be skipped without checking durable files.
        # Keep guard-owned cancellations discoverable across managers/processes,
        # including a reopen persisted only in the WAL after a publication crash.
        self._reversible_settled: set[str] = set()
        self._settled_signatures: dict[
            str, tuple[tuple[int, int, int, int, int], tuple[int, int, int, int, int]]
        ] = {}
        self._settled_content: dict[str, _TerminalContent] = {}
        self._checking: dict[str, object] = {}
        # Reuse immutable Path objects, never directory membership or authority.
        # Each lookup enumerates current names and checks manifest existence.
        self._discovery_rows: dict[str, tuple[str, Path, Path]] = {}
        self._settled_wal_paths: dict[Path, Path] = {}
        # Хотя бы один полный `live_run_ids` в этом процессе дошёл до конца: только
        # после него `_settled` годится как список «про этих решать нечего» для
        # дешёвого `unsettled_run_ids`. До того дешёвый вид честно идёт полным путём.
        self._settled_ready = False
        self.use_verified_wals = False
        self.verified_wal_hits = 0

    @staticmethod
    def _file_signature(path: Path) -> tuple[int, int, int, int, int]:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular run file")
        return (info.st_mtime_ns, info.st_size, info.st_ino, info.st_dev, info.st_ctime_ns)

    def _settled_signature(
            self, manifest_path: Path) -> tuple[tuple[int, int, int, int, int], tuple[int, int, int, int, int]]:
        # Manifest publication is atomic, but a crashed reversible reopen can exist
        # only in the append-only event stream. Both files are therefore part of
        # the cache-coherence boundary.
        wal_path = self._settled_wal_paths.get(manifest_path)
        if wal_path is None:
            wal_path = manifest_path.with_name("events.jsonl")
            self._settled_wal_paths[manifest_path] = wal_path
        return (self._file_signature(manifest_path), self._file_signature(wal_path))

    def _cache_settled(
            self, run_id: str, manifest_path: Path, *,
            signature: tuple[tuple[int, int, int, int, int], tuple[int, int, int, int, int]] | None = None,
            reversible: bool = False, content: _TerminalContent | None = None,
    ) -> None:
        with self._thread_lock:
            self._checking.pop(run_id, None)
            try:
                self._settled_signatures[run_id] = (
                    signature if signature is not None else self._settled_signature(manifest_path))
            except OSError:
                self._uncache_settled(run_id)
                return
            self._settled.add(run_id)
            if reversible:
                self._reversible_settled.add(run_id)
            else:
                self._reversible_settled.discard(run_id)
            if content is None:
                self._settled_content.pop(run_id, None)
            else:
                self._settled_content[run_id] = content

    def _uncache_settled(self, run_id: str) -> None:
        with self._thread_lock:
            self._checking.pop(run_id, None)
            self._settled_content.pop(run_id, None)
            self._reversible_settled.discard(run_id)
            self._settled.discard(run_id)
            self._settled_signatures.pop(run_id, None)

    def _validate_id(self, run_id: str) -> str:
        value = str(run_id or "").strip()
        # ``.`` and ``..`` satisfy the character allow-list but are path
        # navigation segments, not identifiers.  Reject them before any
        # create/glob/cache operation can interpret them as directories.
        if not value or value in {".", ".."} or not _SAFE_ID.fullmatch(value):
            raise ValueError("invalid run_id")
        return value

    def _month(self, created_at: str) -> str:
        try:
            current = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            current = dt.datetime.now(dt.timezone.utc)
        return f"{current:%Y-%m}"

    def _find(self, run_id: str) -> Path:
        run_id = self._validate_id(run_id)
        cached = self._paths.get(run_id)
        if cached is not None and (cached / "manifest.json").is_file():
            return cached
        # Only the month component is a wildcard. Path.glob in Python 3.12
        # enumerates every run directory while resolving the literal next part:
        # a cold lookup (including a retained-away run) becomes O(all runs).
        # Probe the exact child in each bucket instead; still inspect every bucket
        # so duplicate identifiers keep failing closed. Do not infer the month
        # from the identifier: imported/custom ids need not encode created_at.
        hits = [bucket / run_id / "manifest.json"
                for bucket in self.root.iterdir()
                if bucket.is_dir() and (bucket / run_id / "manifest.json").exists()
                ] if self.root.exists() else []
        if not hits:
            raise RunNotFound(run_id)
        if len(hits) != 1:
            raise RunConflict(f"run_id {run_id} exists in more than one month")
        path = hits[0].parent
        self._paths[run_id] = path
        return path

    @contextlib.contextmanager
    def _locked(self, run_dir: Path, timeout: float = 30.0) -> Iterator[None]:
        """Cross-thread/process lock whose stale ownership dies with its process.

        ``.run.lock`` is intentionally persistent.  The previous O_EXCL token
        protocol recovered a dead owner by unlinking the path; two waiters
        could both classify the old token as stale, then one could unlink the
        *new* owner's file and enter the critical section beside it.  Kernel
        advisory ownership has no such pathname race and is automatically
        released when a process exits or its descriptor is closed.
        """

        deadline = time.monotonic() + max(0.1, float(timeout))
        lock_path = run_dir / ".run.lock"
        guard = _run_lock_guard(lock_path)
        remaining = max(0.0, deadline - time.monotonic())
        if not guard.acquire(timeout=remaining):
            raise TimeoutError(f"run lock busy: {run_dir.name}")
        fd: int | None = None
        acquired = False
        try:
            _ensure_dir(run_dir)
            try:
                before = os.lstat(lock_path)
            except FileNotFoundError:
                before = None
            if before is not None and (
                    stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode)
                    or before.st_nlink != 1):
                raise RunConflict(
                    f"run lock is not a single regular file: {run_dir.name}"
                )

            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(lock_path), flags, 0o600)
            opened = os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
                raise RunConflict(
                    f"run lock is not a single regular file: {run_dir.name}"
                )
            _chmod(lock_path, 0o600)
            if opened.st_size == 0:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.write(fd, b"\0") != 1:
                    raise OSError("short run lock initialization")
                os.fsync(fd)

            while True:
                if _try_advisory_lock(fd):
                    acquired = True
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"run lock busy: {run_dir.name}")
                time.sleep(min(0.02, max(0.001, deadline - time.monotonic())))

            # Diagnostic ownership only; correctness never depends on parsing
            # or deleting it.  The leading PID keeps a rolling deployment safe
            # from older token-lock code, which will wait rather than steal a
            # live advisory owner's path.
            token = f"{os.getpid()}:advisory-v1:{uuid.uuid4().hex}\n".encode("ascii")
            os.lseek(fd, 0, os.SEEK_SET)
            view = memoryview(token)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short run lock owner write")
                view = view[written:]
            os.fsync(fd)
            try:
                yield
            finally:
                if acquired:
                    with contextlib.suppress(OSError):
                        _release_advisory_lock(fd)
                    acquired = False
        finally:
            if fd is not None:
                os.close(fd)
            guard.release()

    def create(self, context: RunContext, context_markdown: str) -> RunContext:
        """Create one immutable context snapshot and an empty durable event stream."""
        if not isinstance(context, RunContext):
            raise TypeError("context must be RunContext")
        run_id = self._validate_id(context.run_id)
        # Расписка о деградации записи снимка едет ВМЕСТЕ с документом (подкласс str
        # из run_snapshot), поэтому читается ДО str(...) ниже — приведение к обычной
        # строке её срежет. Так расписка потокобезопасна и не стоит agent.py ни строки.
        receipt = getattr(context_markdown, "receipt", None)
        context_payload = str(context_markdown or "").encode("utf-8")
        # ⚠ Пояса по размеру здесь НЕТ, и это то же решение, что в run_snapshot: потолок
        # записи вынесен из этого релиза целиком (Praxis, 05.08 — «требует измерения в
        # байтах, а не в символах… не должен третий раз задерживать формат»). Дефект
        # настоящий: читатель отказывает на 16 МиБ (agent.py:9612), а сюда пишется что
        # дали, и ход остаётся невозобновимым МОЛЧА. Но отказ на этом шве делает её
        # немой прямо на ходе, и выбирать между молчаливой потерей и немотой надо не
        # заплаткой на полях чужого релиза, а отдельным заходом со своей адверсаркой.
        created_at = context.created_at or _utc_now()
        run_dir = self.root / self._month(created_at) / run_id
        _ensure_dir(run_dir.parent)
        try:
            run_dir.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise RunConflict(f"run already exists: {run_id}") from exc
        _chmod(run_dir, 0o700)
        _ensure_dir(run_dir / "results")
        _ensure_dir(run_dir / "artifacts")
        context_path = run_dir / "context.md"
        _atomic_bytes(context_path, context_payload)
        # Create the append target eagerly so its permissions do not depend on process umask.
        _atomic_bytes(run_dir / "events.jsonl", b"")
        persisted_context = replace(
            context,
            context_snapshot=_relative(context_path, self.base),
            status="pending",
            created_at=created_at,
        )
        manifest = {
            "schema": SCHEMA,
            "revision": 1,
            "context": persisted_context.to_dict(),
            "status": "pending",
            "created_at": created_at,
            "updated_at": created_at,
            "started_at": "",
            "terminal_at": "",
            "event_seq": 0,
            "result_seq": 0,
            "artifact_seq": 0,
            "terminal": {},
            "recap": {"status": "not_due"},
            "recovery": {},
            "control": {},
            "context_snapshot_ref": {
                "schema": "praxis.run.context-snapshot.v1",
                "path": "context.md",
                "sha256": _sha256(context_payload),
                "size": len(context_payload),
            },
        }
        _atomic_json(run_dir / "manifest.json", manifest)
        self._paths[run_id] = run_dir
        self.append_event(
            run_id, "run_created", status="pending",
            context_snapshot=dict(manifest["context_snapshot_ref"]),
        )
        if isinstance(receipt, dict) and receipt:
            # Второй носитель расписки. Первый — сам снимок (расписка лежит в блоке
            # власти, под его же sha256, и видна её глазами); третий — счётчик в
            # run_snapshot.COUNTERS. Штатный успех сюда не попадает.
            self.append_event(run_id, "context_snapshot_degraded",
                              degraded=receipt.get("degraded"),
                              snapshot_format=receipt.get("format"),
                              receipt=dict(receipt))
        return persisted_context

    def path(self, run_id: str) -> Path:
        return self._find(run_id)

    def creation_absent(self, run_id: str) -> bool:
        """Unlike manifest lookup, an unfinished run directory counts as custody.

        The caller must hold admission for this fresh allocated ID; this does
        not establish absence of an old, retained-away run.
        """
        import stat
        run_id = self._validate_id(run_id)
        try:
            buckets = list(self.root.iterdir())
        except FileNotFoundError:
            return True
        for bucket in buckets:
            if not stat.S_ISDIR(bucket.stat().st_mode):
                continue
            try:
                (bucket / run_id).lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    def _missing_manifest(self, name: str, directory: Path) -> bool:
        # Ignore an empty reservation, but retain a known run or an orphan WAL.
        if self._paths.get(name) == directory:
            return True
        try:
            (directory / "events.jsonl").lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            pass
        return True

    def _scan_names(self, path, *, months, uncertain):
        """Keep partial listings and expose known IDs if membership is uncertain."""
        found = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if not months or entry.is_dir():
                            found.append(entry.name)
                    except OSError:
                        if uncertain is not None:
                            uncertain.update(n for n, d in self._paths.copy().items()
                                             if d.parent.name == entry.name)
        except OSError:
            if uncertain is not None:
                uncertain.update(n for n, d in self._paths.copy().items()
                                 if months or d.parent == Path(path))
                if not months:
                    uncertain.update(found)
        return sorted(found, key=os.path.normcase)

    def _expose_uncertain(self, result, uncertain):
        if not uncertain:
            return
        returned = set(result)
        for name in sorted(uncertain):
            try:
                run_id = self._validate_id(name)
            except ValueError:
                continue
            self._uncache_settled(run_id)
            if run_id not in returned:
                returned.add(run_id)
                result.append(run_id)

    def _manifest_rows(self, *, uncertain=None) -> list[tuple[str, Path, Path]]:
        """Read current membership. Only full scans collect uncertain candidates."""
        include_missing = uncertain is not None
        result = []
        for month in self._scan_names(self.root, months=True, uncertain=uncertain):
            path = os.path.join(os.fspath(self.root), month)
            names = self._scan_names(path, months=False, uncertain=uncertain)
            for name in names:
                directory = os.path.join(path, name)
                row = self._discovery_rows.get(directory)
                if row is None:
                    run_dir = Path(directory)
                    row = (name, run_dir, run_dir / "manifest.json")
                    self._discovery_rows[directory] = row
                try:
                    # glob admits a literal directory entry even when its final
                    # symlink is broken. Its contents must remain unproven below.
                    row[2].lstat()
                except (FileNotFoundError, NotADirectoryError):
                    if not include_missing or not self._missing_manifest(name, row[1]):
                        continue
                except OSError:
                    if include_missing:
                        uncertain.add(name)
                        result.append(row)
                        continue
                    # A readable run directory need not be searchable (r--/no x).
                    # glob can still see its names; preserve that fail-open case.
                    # Only this exceptional branch walks an individual run dir.
                    try:
                        with os.scandir(row[1]) as entries:
                            present = any(os.path.normcase(e.name)
                                          == os.path.normcase("manifest.json")
                                          for e in entries)
                    except OSError:
                        continue
                    if not present:
                        continue
                result.append(row)
        return result

    def run_ids(self) -> list[str]:
        """Return all durable run ids in stable creation-directory order."""
        if not self.root.exists():
            return []
        result: list[str] = []
        for run_id, run_dir, manifest_path in self._manifest_rows():
            try:
                self._validate_id(run_id)
            except ValueError:
                continue
            self._paths[run_id] = run_dir
            result.append(run_id)
        return result

    def manifest(self, run_id: str) -> dict:
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            # Cold retention deliberately removes old terminal WALs while keeping
            # their atomically published manifests forever. There is no crash tail
            # to replay when the stream is absent; the manifest is the retained
            # control-plane record. A live manifest still requires its WAL and
            # therefore fails closed below. The per-run lock also means a reversible
            # guard reopen cannot create a fresh tail between this check and return.
            raw = _read_json(run_dir / "manifest.json")
            if (str(raw.get("status") or "") in TERMINAL_STATUSES
                    and not (run_dir / "events.jsonl").exists()):
                return raw
            return self._manifest_locked(run_dir)

    def _scan_wal(self, path: Path, expected: int, reusable: bool,
                  proofs: _WalProofs | None, validator, signature) -> tuple[bytes, bytes | None]:
        """Return a content digest and optional tag, or leave the run visible."""
        size = signature[1]
        with _scan_file(path, signature) as stream:
            if size > _WAL_SNAPSHOT_MAX:
                # Separate domain for the reverse block order. No snapshot, no disk tag.
                digest = hashlib.sha256(b"reverse-64k/" + str(size).encode() + b"/")
                if not reusable:
                    seq = self._last_event_seq(path.parent, strict=True,
                                               snapshot=_StreamingWal(stream, digest, size))
                    if seq != expected:
                        raise RunError("WAL cursor mismatch")
                else:
                    for _ in _reverse_blocks(stream, size, digest):
                        pass
                return digest.digest(), None
            data = stream.read(size + 1)
        if len(data) != size:
            raise RunError("WAL changed during inspection")
        digest = hashlib.sha256(data).digest()
        tag = (proofs.tag(path, digest, expected, validator) if proofs is not None and expected > 0
               and data.endswith(b"\n") else None)
        if not reusable and (tag is None or tag not in proofs.previous):
            if self._last_event_seq(path.parent, strict=True, snapshot=data) != expected:
                raise RunError("WAL cursor mismatch")
        return digest, tag

    def _inspect_terminal(self, path: Path, previous: _TerminalContent | None,
                          proofs: _WalProofs | None):
        before = self._settled_signature(path)
        size = before[0][1]
        if size > MAX_ARCHIVE_OBJECT_SIZE:
            raise RunError("manifest too large for unlocked inspection")
        with _scan_file(path, before[0]) as stream:
            data = stream.read(size + 1)
        if len(data) != size:
            raise RunError("manifest changed during inspection")
        digest = hashlib.sha256(data).digest()
        if previous is not None and (previous.path != path or digest != previous.manifest):
            return None
        validator = _wal_validator()
        reusable = previous is not None and validator == previous.validator
        if reusable:
            # Both the exact bytes and the parsing rules must still match.
            seq, reversible = previous.cursor, previous.reversible
        else:
            raw = _read_json(_ManifestSnapshot(path, data))
            status, seq = raw.get("status"), raw.get("event_seq")
            if status not in TERMINAL_STATUSES or type(seq) is not int or seq < 1:
                return None
            guard = raw.get("resume_stale_guard", {})
            if not isinstance(guard, dict):
                return None
            reversible = status == "cancelled" and guard.get("phase") == "closed"
        wal, tag = self._scan_wal(path.with_name("events.jsonl"), seq, reusable,
                                  proofs, validator, before[1])
        after = self._settled_signature(path)
        if before != after or (previous is not None and wal != previous.wal):
            return None
        if validator != _wal_validator():
            return None
        return after, _TerminalContent(path, digest, wal, seq, reversible, tag, validator)

    def live_run_ids(self) -> list[str]:
        """Full scan. Only a stable pair of verified contents can skip locked replay.

        Metadata brackets the inspection, never substitutes for reading. A changed
        terminal is returned for locked replay before the next full inspection.
        """
        result = []
        uncertain = set()
        rows = self._manifest_rows(uncertain=uncertain)
        proofs = _WalProofs.load() if self.use_verified_wals and rows else None
        ticket = object()
        seen = set()
        for run_id, run_dir, manifest_path in rows:
            try:
                self._validate_id(run_id)
            except ValueError:
                continue
            if run_id in seen:
                # Never let a later directory settle a different run with this ID.
                self._paths.pop(run_id, None)
                uncertain.add(run_id)
                continue
            seen.add(run_id)
            self._paths[run_id] = run_dir
            if run_id in uncertain:
                continue
            # The manager is shared. A later scan or writer may invalidate the
            # verdict while this thread reads. Never hold a lock across the scan.
            with self._thread_lock:
                self._checking[run_id] = ticket
                prior = self._settled_content.get(run_id)
            try:
                verdict = self._inspect_terminal(manifest_path, prior, proofs)
            except (OSError, RunError, ValueError, TypeError, OverflowError, RecursionError):
                verdict = None
            with self._thread_lock:
                if verdict is None:
                    self._uncache_settled(run_id)
                    result.append(run_id)
                    continue
                signature, content = verdict
                if self._checking.get(run_id) is not ticket:
                    if self._settled_content.get(run_id) != content:
                        result.append(run_id)
                    continue
                if content.tag is not None:
                    proofs.remember(content.tag)
                self._cache_settled(run_id, manifest_path, signature=signature,
                                    reversible=content.reversible, content=content)
        self._expose_uncertain(result, uncertain)
        self.verified_wal_hits = proofs.hits if proofs is not None else 0
        if proofs is not None:
            proofs.save()
        self._settled_ready = True
        return result

    def unsettled_run_ids(self) -> list[str]:
        """Дешёвый вид «кто ещё может быть жив» — только для горячего пути (07.11).

        Это оптимистичная проекция последнего полного обхода. Для актуальной
        проверки байтов нужны live_run_ids или строгий читатель конкретного хода.
        Сомнительные после полного обхода остаются в выдаче до новой проверки.

        Здесь — только листинг каталогов месяцев. Имена, которые прошлый ПОЛНЫЙ обход уже
        признал терминальными, не трогаются вовсе; остальные (живые, новые, сомнительные)
        проверяются так же, как в `_manifest_rows` (манифест на месте). До первого полного
        обхода в процессе кэша вердиктов нет — тогда идём полным путём.

        Guard-owned cancelled — исключение: эти обратимые терминальные прогоны
        НЕ пропускаются. Их обычный locked manifest/WAL reader у вызывающего замечает
        authorize_resume другого менеджера или процесса, даже после WAL-only crash.
        Никакой process-local generation не может служить такой границей когерентности.
        Остальные терминальные прогоны не требуют stat; стоимость зависит от живых,
        новых и обратимых прогонов, а не от всей терминальной истории. Для доставки,
        жнеца и возобновления по-прежнему нужен полный `live_run_ids`.
        """
        if not self._settled_ready:
            return self.live_run_ids()
        result = []
        uncertain = set()
        seen = set()
        for month in self._scan_names(self.root, months=True, uncertain=uncertain):
            path = os.path.join(os.fspath(self.root), month)
            for name in self._scan_names(path, months=False, uncertain=uncertain):
                if name in seen:
                    self._paths.pop(name, None)
                    uncertain.add(name)
                    continue
                seen.add(name)
                content = self._settled_content.get(name)
                if (content is not None and not content.reversible
                        and content.path.parts[-3] == month):
                    continue
                try:
                    run_id = self._validate_id(name)
                except ValueError:
                    continue
                directory = os.path.join(path, name)
                row = self._discovery_rows.get(directory)
                if row is None:
                    run_dir = Path(directory)
                    row = (name, run_dir, run_dir / "manifest.json")
                    self._discovery_rows[directory] = row
                try:
                    row[2].lstat()
                except (FileNotFoundError, NotADirectoryError):
                    if not self._missing_manifest(name, row[1]):
                        continue
                except OSError:
                    pass  # как в `_manifest_rows`: нечитаемое — не доказательство отсутствия
                self._paths[run_id] = row[1]
                result.append(run_id)
        self._expose_uncertain(result, uncertain)
        return result

    def status(self, run_id: str, *, max_events: int | None = None,
               max_bytes: int | None = None,
               deadline_monotonic: float | None = None) -> dict:
        """Return a compact control-plane view derived from durable evidence."""
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            ledger = self._tool_ledger_locked(
                run_dir, max_events=max_events, max_bytes=max_bytes,
                deadline_monotonic=deadline_monotonic,
            )
            return self._status_locked(manifest, ledger)

    def live_run_summaries(self) -> list[dict]:
        """Orientation without historical locks or full tool-ledger reconstruction.

        Discovery retains every unproven run, including WAL-only reopen. Busy or
        unreadable live manifests stay visible as unknown rather than blocking
        the entire instrument. Detailed control still uses status().
        """
        rows = []
        identifiers = self.live_run_ids()
        deadline = time.monotonic() + 2.0
        for run_id in identifiers:
            try:
                run_dir = self._find(run_id)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("live manifest observation budget exhausted")
                with self._locked(run_dir, timeout=min(.2, remaining)):
                    manifest = self._manifest_locked(run_dir)
                row = self._manifest_listing_row(run_id, manifest)
                if row['status'] in TERMINAL_STATUSES:
                    continue
            except (OSError, RunError, ValueError, TypeError, TimeoutError) as exc:
                row = {'run_id':run_id, 'status':'unknown', 'kind':'',
                       'created_at':'', 'observation_error':str(exc)}
            rows.append(row)
        return sorted(rows, key=lambda r:(r.get('created_at',''),r['run_id']), reverse=True)

    def list_runs(self, *, statuses: set[str] | tuple[str, ...] | list[str] | None = None,
                  kind: str = "", limit: int | None = None) -> list[dict]:
        """List compact run statuses newest-first without exposing private paths.

        Selection is manifest-first: all manifests are locked and reduced from
        only their uncommitted WAL tail, then filters and the recent-history
        limit are applied before the selected runs' full tool ledgers are
        reduced.  A positive ``limit`` is therefore a history budget, not a
        safety cap: non-terminal and attention runs remain visible even when
        their number exceeds it.  An explicit zero still requests no rows.
        """
        return self.run_listing(statuses=statuses, kind=kind, limit=limit)["items"]

    @staticmethod
    def _manifest_listing_row(run_id: str, manifest: dict) -> dict:
        """Return the fields needed to filter/sort a run without reading its WAL."""
        context = dict(manifest.get("context") or {})
        status = str(manifest.get("status") or "pending")
        attention = status in ATTENTION_STATUSES
        return {
            "run_id": str(context.get("run_id") or run_id),
            "status": status,
            "kind": str(context.get("kind") or ""),
            "created_at": str(
                manifest.get("created_at") or context.get("created_at") or ""
            ),
            "attention": attention,
            "retain_in_limited_listing": (
                status in NONTERMINAL_STATUSES or attention
            ),
        }

    @staticmethod
    def _select_listing_rows(rows: list[dict], limit: int | None) -> list[dict]:
        """Apply a soft history limit while retaining operationally live rows."""
        if limit is None:
            return rows
        budget = max(0, int(limit))
        if budget == 0:
            return []
        retained = [row for row in rows if row["retain_in_limited_listing"]]
        retained_ids = {row["run_id"] for row in retained}
        slots = max(0, budget - len(retained))
        if slots:
            retained.extend(
                row for row in rows
                if row["run_id"] not in retained_ids
            )
            retained = retained[:budget]
        retained.sort(
            key=lambda row: (str(row.get("created_at") or ""), row["run_id"]),
            reverse=True,
        )
        return retained

    def run_listing(self, *,
                    statuses: set[str] | tuple[str, ...] | list[str] | None = None,
                    kind: str = "", limit: int | None = None) -> dict:
        """Project runs plus exact all-history counts from durable manifests.

        ``counts`` and ``total`` cover every manifest matching ``kind``; a
        status filter affects only returned items.  Full event-ledger reduction
        happens after filtering, sorting and selection, keeping old terminal
        history cheap while preserving the detailed status contract for every
        visible card.
        """
        wanted = set(statuses or ())
        unknown = wanted.difference(RUN_STATUSES)
        if unknown:
            raise ValueError(f"unknown run statuses: {sorted(unknown)}")
        kind_filter = str(kind or "").strip()
        indexed: list[dict] = []
        for run_id in self.run_ids():
            # ``manifest`` holds the per-run lock and reconciles only a crash
            # tail newer than its durable event cursor. It does not build the
            # historical tool-call ledger used by ``status``.
            row = self._manifest_listing_row(run_id, self.manifest(run_id))
            if kind_filter and row["kind"] != kind_filter:
                continue
            indexed.append(row)

        counts = {status: 0 for status in sorted(RUN_STATUSES)}
        for row in indexed:
            status = row["status"]
            counts[status] = counts.get(status, 0) + 1

        candidates = [
            row for row in indexed if not wanted or row["status"] in wanted
        ]
        candidates.sort(
            key=lambda row: (str(row.get("created_at") or ""), row["run_id"]),
            reverse=True,
        )
        selected = self._select_listing_rows(candidates, limit)
        items = [self.status(row["run_id"]) for row in selected]
        return {
            "schema": LISTING_SCHEMA,
            "items": items,
            "counts": counts,
            "total": len(indexed),
            "visible": len(items),
            "limited": len(items) < len(candidates),
            "active": sum(counts.get(status, 0) for status in NONTERMINAL_STATUSES),
            "attention": sum(counts.get(status, 0) for status in ATTENTION_STATUSES),
        }

    def list(self, *, statuses: set[str] | tuple[str, ...] | list[str] | None = None,
             kind: str = "", limit: int | None = None) -> list[dict]:
        """Control-plane alias for :meth:`list_runs`."""
        return self.list_runs(statuses=statuses, kind=kind, limit=limit)

    def context(self, run_id: str) -> RunContext:
        manifest = self.manifest(run_id)
        return RunContext.from_dict(manifest.get("context") or {}).with_status(
            str(manifest.get("status") or "pending"))

    def events(self, run_id: str, *, strict: bool = False,
               max_events: int | None = None,
               max_bytes: int | None = None,
               deadline_monotonic: float | None = None) -> list[dict]:
        """Read events with optional reconstruction-resource bounds.

        Ordinary callers retain the complete historical view.  Recovery
        planning supplies generous explicit bounds so a corrupt or
        adversarially large WAL fails closed before it is materialised as an
        unbounded Python list.  These are evidence-read budgets, not limits on
        how many tool calls a live run may make.
        """
        return self._read_events(
            self._find(run_id), strict=strict,
            max_events=max_events, max_bytes=max_bytes,
            deadline_monotonic=deadline_monotonic,
        )

    def iter_events(self, run_id: str, *, reverse: bool = False,
                    strict: bool = False) -> Iterator[dict]:
        """Stream events without materialising a long-lived run log.

        Reverse iteration is used by receipt lookup and WAL repair: those
        callers normally need only the newest few records and must not pay an
        ever-growing full-log read on every delivery.
        """
        run_dir = self._find(run_id)
        yield from (self._iter_events_reverse(run_dir, strict=strict)
                    if reverse else self._iter_events(run_dir, strict=strict))

    def _read_events(self, run_dir: Path, *, strict: bool = False,
                     max_events: int | None = None,
                     max_bytes: int | None = None,
                     deadline_monotonic: float | None = None) -> list[dict]:
        return list(self._iter_events(
            run_dir, strict=strict, max_events=max_events,
            max_bytes=max_bytes, deadline_monotonic=deadline_monotonic,
        ))

    def _iter_events(self, run_dir: Path, *, strict: bool = False,
                     strict_json: bool = False,
                     max_events: int | None = None,
                     max_bytes: int | None = None,
                     deadline_monotonic: float | None = None) -> Iterator[dict]:
        path = run_dir / "events.jsonl"
        event_cap = None if max_events is None else max(1, int(max_events))
        byte_cap = None if max_bytes is None else max(1, int(max_bytes))
        byte_count = 0
        event_count = 0
        try:
            # Only the authoritative ResultRef path requests strict_json.
            source = (safe_evidence_stream(path) if strict_json
                      else path.open(encoding="utf-8", newline="\n" if strict else None))
            with source as stream:
                remaining = MAX_ARCHIVE_OBJECT_SIZE
                def bounded_lines():
                    nonlocal remaining
                    while True:
                        line = stream.readline(remaining + 1)
                        if len(line) > remaining:
                            raise RunError("event evidence byte budget exceeded")
                        if not line:
                            return
                        remaining -= len(line)
                        yield line.decode("utf-8")
                lines = bounded_lines() if strict_json else stream
                for line_no, line in enumerate(lines, 1):
                    if (deadline_monotonic is not None
                            and time.monotonic() > float(deadline_monotonic)):
                        raise RunError(
                            "event evidence planning-time budget exceeded"
                        )
                    byte_count += len(line.encode("utf-8"))
                    if byte_cap is not None and byte_count > byte_cap:
                        raise RunError(
                            f"event evidence byte budget exceeded "
                            f"({byte_count} > {byte_cap})"
                        )
                    if not line.endswith("\n"):
                        if strict:
                            raise RunError(f"unterminated event JSON at {path}:{line_no}")
                        continue
                    try:
                        row = (_strict_json_loads(line) if strict or strict_json
                               else json.loads(line))
                    except (ValueError, RecursionError):
                        if strict:
                            raise RunError(f"invalid event JSON at {path}:{line_no}")
                        continue
                    if isinstance(row, dict):
                        event_count += 1
                        if event_cap is not None and event_count > event_cap:
                            raise RunError(
                                f"event evidence count budget exceeded "
                                f"({event_count} > {event_cap})"
                            )
                        yield row
                    elif strict:
                        raise RunError(f"event JSON is not an object at {path}:{line_no}")
        except FileNotFoundError as exc:
            # 13.09: у ТЕРМИНАЛЬНОГО прогона нет events.jsonl — пустой поток, не отказ.
            # Ретенция 12.09 сняла события у 65 июльских прогонов, и на них при каждом
            # старте падали сверка исходящих (`outstanding_tools`) и рука
            # `list_active_runs`. Манифест такого прогона остаётся истиной о статусе.
            # Живой прогон без событий — по-прежнему отказ (fail closed): его WAL нужен.
            if self._events_may_be_absent(run_dir):
                return
            raise RunError(f"cannot read event stream for {run_dir.name}: {exc}") from exc
        except (OSError, ContractError, UnicodeError) as exc:
            raise RunError(f"cannot read event stream for {run_dir.name}: {exc}") from exc

    def _events_may_be_absent(self, run_dir: Path) -> bool:
        """Прогон терминален по манифесту — событий у него может уже не быть (ретенция)."""
        try:
            raw = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return str((raw or {}).get("status") or "") in TERMINAL_STATUSES

    def _iter_events_reverse(self, run_dir: Path, *, strict: bool = False, replay: bool = False,
                             snapshot: bytes | _StreamingWal | None = None) -> Iterator[dict]:
        """Yield JSONL records newest-first using bounded reverse chunks."""
        path = run_dir / "events.jsonl"
        if snapshot is None and not path.exists():
            if self._events_may_be_absent(run_dir):
                return                              # 13.09: см. _iter_events — пусто, не отказ
            raise RunError(f"cannot read event stream for {run_dir.name}: events.jsonl is missing")
        try:
            large = isinstance(snapshot, _StreamingWal)
            source = (contextlib.nullcontext(snapshot.stream) if large else
                      path.open("rb") if snapshot is None else io.BytesIO(snapshot))
            with source as stream:
                stream.seek(0, os.SEEK_END)
                initial_size = stream.tell()
                if large and initial_size != snapshot.size:
                    raise RunError("WAL size changed before streaming")
                blocks = _reverse_blocks(stream, initial_size, snapshot.digest if large else None)
                for raw in _reverse_lines(blocks, MAX_ARCHIVE_OBJECT_SIZE if large else None):
                    if not raw:
                        if strict:
                            raise RunError(f"empty event row in {path}")
                        continue
                    try:
                        row = (_strict_json_loads(raw.decode("utf-8"))
                               if strict or replay else json.loads(raw))
                    except (ValueError, RecursionError) as exc:
                        # Append recovery historically skips broken JSON syntax.
                        # Duplicate fields and non-JSON constants are ambiguous
                        # transitions, never eligible for crash replay.
                        if not strict and (not replay or isinstance(exc, json.JSONDecodeError)):
                            continue
                        raise RunError(f"invalid event JSON in {path}") from exc
                    if not isinstance(row, dict):
                        if strict:
                            raise RunError(f"event JSON is not an object in {path}")
                        continue
                    yield row
        except (OSError, ContractError, UnicodeError) as exc:
            raise RunError(f"cannot read event stream for {run_dir.name}: {exc}") from exc

    @staticmethod
    def _max_numbered_file(path: Path) -> int:
        highest = 0
        for item in path.iterdir() if path.exists() else ():
            match = re.match(r"^(\d+)-", item.name)
            if match:
                highest = max(highest, int(match.group(1)))
        return highest

    def _manifest_locked(self, run_dir: Path) -> dict:
        """Load a manifest and replay any WAL events not committed before a crash."""
        path = run_dir / "manifest.json"
        manifest = _read_json(path)
        # Coercion here would rewrite a damaged cursor before a proof reader sees it.
        known_seq = manifest.get("event_seq")
        if type(known_seq) is not int or known_seq < 0:
            raise RunError(f"invalid event cursor in {path}")
        changed = False
        pending_rows: list[dict] = []
        for row in self._iter_events_reverse(run_dir, replay=True):
            seq = row.get("seq")
            if type(seq) is not int or seq < 1:
                raise RunError(f"invalid event sequence in {run_dir}")
            if seq <= known_seq:
                break
            pending_rows.append(row)
        # Reverse scanning stops at the manifest's durable cursor. Replay only
        # the crash tail, in original order, rather than rescanning all history.
        for seq, row in enumerate(reversed(pending_rows), known_seq + 1):
            if row["seq"] != seq:
                raise RunError(f"non-contiguous crash tail in {run_dir}")
            kind = str(row.get("kind") or "")
            if kind == "resume_stale_reopened":
                # Reopening a guard-owned terminal is one WAL transaction.  Do
                # not replay it as status_changed plus authorization: a crash
                # between those records exposed paused + cancelled metadata.
                manifest["status"] = "paused"
                manifest["terminal_at"] = ""
                manifest["terminal"] = {}
                manifest["recap"] = {"status": "not_due"}
                manifest["control"] = {}
                manifest["resume_stale_guard"] = {}
            elif kind in {"resume_stale_closed", "resume_stale_attention"}:
                before = str(row.get("previous_status") or manifest.get("status") or "paused")
                attention = kind == "resume_stale_attention"
                status = before if attention else "cancelled"
                manifest["status"] = status
                guard = dict(manifest.get("resume_stale_guard") or {})
                guard.update({
                    "phase": "attention" if attention else "closed",
                    "previous_status": before,
                    "progress": list(row.get("progress") or guard.get("progress") or ()),
                    ("attention_at" if attention else "closed_at"): row.get("at") or _utc_now(),
                })
                if attention:
                    guard["blockers"] = dict(row.get("blockers") or {})
                else:
                    manifest["terminal_at"] = row.get("at") or _utc_now()
                    manifest["terminal"] = {
                        "status": "cancelled", "reason": str(row.get("reason") or ""),
                    }
                    manifest["control"] = {}
                    recap = dict(manifest.get("recap") or {})
                    if recap.get("status") in (None, "not_due"):
                        recap["status"] = "pending"
                    manifest["recap"] = recap
                manifest["resume_stale_guard"] = guard
            elif kind == "status_changed":
                if row.get("control_action") == "resolve_linked_read":
                    if manifest.get("status") != "in_doubt" or manifest.get("control"):
                        raise RunConflict("linked read recovery conflicts with source status")
                    self._assert_terminalizable_locked(run_dir)
                status = str(row.get("to_status") or manifest.get("status") or "pending")
                manifest["status"] = status
                if status == "running" and not manifest.get("started_at"):
                    manifest["started_at"] = row.get("at") or _utc_now()
                if status in TERMINAL_STATUSES:
                    manifest["terminal_at"] = row.get("at") or _utc_now()
                    manifest["terminal"] = {
                        "status": status, "reason": str(row.get("reason") or ""),
                    }
                    manifest["control"] = {}
                    recap = dict(manifest.get("recap") or {})
                    if recap.get("status") in (None, "not_due"):
                        recap["status"] = "pending"
                    manifest["recap"] = recap
            elif kind == "tool_result":
                result_id = str((row.get("result") or {}).get("result_id") or "")
                match = re.fullmatch(r"result-(\d+)", result_id)
                if match:
                    manifest["result_seq"] = max(
                        int(manifest.get("result_seq") or 0), int(match.group(1)))
            elif kind == "artifact_created":
                artifact_id = str((row.get("artifact") or {}).get("artifact_id") or "")
                match = re.fullmatch(r"artifact-(\d+)", artifact_id)
                if match:
                    manifest["artifact_seq"] = max(
                        int(manifest.get("artifact_seq") or 0), int(match.group(1)))
            elif kind in {"recap_written", "recap_recovered"}:
                recap = dict(manifest.get("recap") or {})
                recap.update({
                    "status": "written", "path": "RECAP.md",
                    "sha256": str(row.get("sha256") or recap.get("sha256") or ""),
                    "size": int(row.get("size") or recap.get("size") or 0),
                    "written_at": str(row.get("at") or recap.get("written_at") or ""),
                })
                recap.setdefault("promotion", {
                    "status": "pending" if self.promotion_hook is not None else "not_configured",
                })
                manifest["recap"] = recap
            elif kind == "run_promoted":
                recap = dict(manifest.get("recap") or {})
                promotion = dict(recap.get("promotion") or {})
                promotion.update({
                    "status": "done", "event_id": str(row.get("event_id") or ""),
                    "promoted_at": str(row.get("at") or ""),
                })
                recap["promotion"] = promotion
                manifest["recap"] = recap
            elif kind == "control_requested":
                manifest["control"] = {
                    "action": str(row.get("action") or ""),
                    "requested_by": str(row.get("requested_by") or ""),
                    "reason": str(row.get("reason") or ""),
                    "requested_at": str(row.get("at") or ""),
                }
            manifest["event_seq"] = seq
            manifest["updated_at"] = str(row.get("at") or manifest.get("updated_at") or _utc_now())
            changed = True

        result_seq = self._max_numbered_file(run_dir / "results")
        artifact_seq = self._max_numbered_file(run_dir / "artifacts")
        if result_seq > int(manifest.get("result_seq") or 0):
            manifest["result_seq"] = result_seq
            recovery = dict(manifest.get("recovery") or {})
            recovery["orphan_result_files"] = result_seq
            manifest["recovery"] = recovery
            changed = True
        if artifact_seq > int(manifest.get("artifact_seq") or 0):
            manifest["artifact_seq"] = artifact_seq
            recovery = dict(manifest.get("recovery") or {})
            recovery["orphan_artifact_files"] = artifact_seq
            manifest["recovery"] = recovery
            changed = True

        recap_path = run_dir / "RECAP.md"
        recap = dict(manifest.get("recap") or {})
        if recap_path.is_file() and recap.get("status") != "written":
            payload = recap_path.read_bytes()
            row = self._event_locked(run_dir, manifest, "recap_recovered", {
                "path": "RECAP.md", "sha256": _sha256(payload), "size": len(payload),
            })
            recap.update({
                "status": "written", "path": "RECAP.md", "sha256": _sha256(payload),
                "size": len(payload), "written_at": row["at"],
                "promotion": {
                    "status": "pending" if self.promotion_hook is not None else "not_configured",
                },
            })
            manifest["recap"] = recap
            changed = True

        if changed:
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = _utc_now()
            _atomic_json(path, manifest)
        if str(manifest.get("status") or "") not in TERMINAL_STATUSES:
            # Guard-owned terminals are exceptionally reversible. WAL replay can
            # reopen a raw cancelled manifest after live_run_ids() cached it as
            # settled, so invalidate only when the effective manifest is live.
            self._uncache_settled(run_dir.name)
        return manifest

    def _last_event_seq(self, run_dir: Path, *, strict: bool = False,
                        snapshot: bytes | _StreamingWal | None = None) -> int:
        last_seq: int | None = None
        expected_seq: int | None = None
        for row in self._iter_events_reverse(run_dir, strict=strict, snapshot=snapshot):
            raw_seq = row.get("seq")
            if strict:
                # Replay relies on a contiguous, one-based integer cursor. Do
                # not let bool-as-int, coercible strings, missing cursors,
                # duplicates, or gaps bless an unreplayable terminal verdict.
                if (not isinstance(raw_seq, int) or isinstance(raw_seq, bool)
                        or raw_seq < 1):
                    raise RunError(
                        f"invalid event sequence in {run_dir / 'events.jsonl'}")
                if expected_seq is not None and raw_seq != expected_seq:
                    raise RunError(
                        f"non-contiguous event sequence in {run_dir / 'events.jsonl'}")
                expected_seq = raw_seq - 1
            if last_seq is None:
                try:
                    last_seq = int(raw_seq or 0)
                except (TypeError, ValueError):
                    pass
            if last_seq is not None and not strict:
                return last_seq
        if strict and last_seq is not None and expected_seq != 0:
            raise RunError(
                f"non-contiguous event sequence in {run_dir / 'events.jsonl'}")
        return last_seq or 0

    def _event_locked(self, run_dir: Path, manifest: dict, kind: str, data: dict) -> dict:
        seq = max(int(manifest.get("event_seq") or 0), self._last_event_seq(run_dir)) + 1
        row = {
            **data,
            "schema": EVENT_SCHEMA,
            "id": f"{run_dir.name}:evt:{seq:08d}",
            "run_id": run_dir.name,
            "seq": seq,
            "at": _utc_now(),
            "kind": str(kind),
        }
        _append_jsonl(run_dir / "events.jsonl", row)
        manifest["event_seq"] = seq
        return row

    def append_event(self, run_id: str, kind: str, **data: Any) -> dict:
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            row = self._event_locked(run_dir, manifest, kind, data)
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = row["at"]
            _atomic_json(run_dir / "manifest.json", manifest)
            return row

    def append_event_once(self, run_id: str, kind: str, receipt_key: str,
                          **data: Any) -> dict:
        """Append one keyed receipt, or return the byte-equivalent prior one.

        The lookup and append share the run lock, so concurrent reconciliation
        workers cannot create two success/failure receipts for one effect.
        """
        key = str(receipt_key or "").strip()
        if not key:
            raise ValueError("receipt_key must not be empty")
        payload = {**data, "receipt_key": key}
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            for row in self._iter_events_reverse(run_dir):
                if row.get("kind") != str(kind) or row.get("receipt_key") != key:
                    continue
                observed = {field: row.get(field) for field in payload}
                if observed != payload:
                    raise RunConflict(
                        f"{run_id}: receipt {kind}/{key} already has different content")
                return row
            row = self._event_locked(run_dir, manifest, kind, payload)
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = row["at"]
            _atomic_json(run_dir / "manifest.json", manifest)
            return row

    def _tool_ledger_locked(self, run_dir: Path, *,
                            max_events: int | None = None,
                            max_bytes: int | None = None,
                            deadline_monotonic: float | None = None) -> dict[str, Any]:
        starts: dict[str, dict] = {}
        outcomes: dict[str, dict] = {}
        unknown_results: list[dict] = []
        conflicting_starts: list[dict] = []
        for row in self._iter_events(
                run_dir, max_events=max_events, max_bytes=max_bytes,
                deadline_monotonic=deadline_monotonic):
            kind = str(row.get("kind") or "")
            call_id = str(row.get("call_id") or "")
            if not call_id:
                continue
            if kind == "tool_started":
                previous = starts.get(call_id)
                if previous is None:
                    starts[call_id] = row
                elif any(previous.get(key) != row.get(key) for key in (
                        "tool", "args", "side_effect", "idempotent", "idempotency_key")):
                    conflicting_starts.append(row)
            elif kind == "status_changed" and row.get("control_action") == "resolve_linked_read":
                # The read receipt and the existing reply's terminal transition
                # were committed in ONE append (run_read_recovery). Never infer
                # a result or apply this exception to any other tool or argument.
                if _linked_read_closed(row, starts.get(call_id, {})) and call_id not in outcomes:
                    outcomes[call_id] = row
                else:
                    unknown_results.append(row)
            elif kind in TOOL_OUTCOME_KINDS:
                if call_id not in starts:
                    unknown_results.append(row)
                else:
                    # Retries may add a later observed outcome for the same
                    # durable intent (for example failed delivery, then an
                    # accepted idempotent retry). The newest receipt is the
                    # reducer's evidence; either one closes the started call.
                    outcomes[call_id] = row
        outstanding = {
            call_id: row for call_id, row in starts.items() if call_id not in outcomes
        }
        return {
            "starts": starts,
            "outcomes": outcomes,
            "outstanding": outstanding,
            "unknown_results": unknown_results,
            "conflicting_starts": conflicting_starts,
        }

    @staticmethod
    def _status_locked(manifest: dict, ledger: dict[str, Any]) -> dict:
        context = dict(manifest.get("context") or {})
        outstanding = dict(ledger.get("outstanding") or {})
        unknown_results = list(ledger.get("unknown_results") or ())
        conflicting_starts = list(ledger.get("conflicting_starts") or ())
        return {
            "schema": STATUS_SCHEMA,
            "run_id": str(context.get("run_id") or ""),
            "status": str(manifest.get("status") or "pending"),
            "revision": int(manifest.get("revision") or 0),
            "kind": str(context.get("kind") or ""),
            "goal": str(context.get("goal") or ""),
            "principal_id": str(context.get("principal_id") or ""),
            "scope": str(context.get("scope") or ""),
            "created_at": str(manifest.get("created_at") or context.get("created_at") or ""),
            "updated_at": str(manifest.get("updated_at") or ""),
            "terminal_at": str(manifest.get("terminal_at") or ""),
            "requested_control": dict(manifest.get("control") or {}),
            "outstanding_call_ids": sorted(outstanding),
            "unknown_result_call_ids": sorted({
                str(row.get("call_id") or "") for row in unknown_results
                if row.get("call_id")
            }),
            "conflicting_start_call_ids": sorted({
                str(row.get("call_id") or "") for row in conflicting_starts
                if row.get("call_id")
            }),
            "terminalizable": not (outstanding or unknown_results or conflicting_starts),
        }

    def outstanding_tools(self, run_id: str, *, max_events: int | None = None,
                          max_bytes: int | None = None,
                          deadline_monotonic: float | None = None) -> dict[str, dict]:
        """Return unresolved ``tool_started`` receipts keyed by call id."""
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            self._manifest_locked(run_dir)
            outstanding = self._tool_ledger_locked(
                run_dir, max_events=max_events, max_bytes=max_bytes,
                deadline_monotonic=deadline_monotonic,
            )["outstanding"]
            # Event rows contain only JSON values; round-tripping prevents a
            # control caller from mutating a shared in-memory projection.
            return json.loads(json.dumps(outstanding, ensure_ascii=False))

    @staticmethod
    def _terminal_blockers(ledger: dict[str, Any]) -> dict[str, list[str]]:
        return {
            "outstanding_call_ids": sorted((ledger.get("outstanding") or {}).keys()),
            "unknown_result_call_ids": sorted({
                str(row.get("call_id") or "")
                for row in (ledger.get("unknown_results") or ()) if row.get("call_id")
            }),
            "conflicting_start_call_ids": sorted({
                str(row.get("call_id") or "")
                for row in (ledger.get("conflicting_starts") or ()) if row.get("call_id")
            }),
        }

    def _assert_terminalizable_locked(self, run_dir: Path) -> None:
        blockers = self._terminal_blockers(self._tool_ledger_locked(run_dir))
        if any(blockers.values()):
            rendered = ", ".join(
                f"{name}={values}" for name, values in blockers.items() if values
            )
            raise RunConflict(f"{run_dir.name}: terminalization blocked; {rendered}")

    def _transition_locked(self, run_dir: Path, manifest: dict, status: str, *,
                           reason: str = "",
                           expected: str | set[str] | tuple[str, ...] | None = None,
                           details: dict | None = None,
                           audit: dict | None = None) -> dict:
        before = str(manifest.get("status") or "pending")
        if before == status:
            return manifest
        if expected is not None:
            allowed_expected = {expected} if isinstance(expected, str) else set(expected)
            if before not in allowed_expected:
                raise RunConflict(
                    f"{run_dir.name}: expected {sorted(allowed_expected)}, found {before}")
        if status not in _TRANSITIONS.get(before, frozenset()):
            raise InvalidTransition(f"{run_dir.name}: {before} -> {status}")
        if status in TERMINAL_STATUSES:
            self._assert_terminalizable_locked(run_dir)
        payload: dict[str, Any] = {"from_status": before, "to_status": status}
        if reason:
            payload["reason"] = str(reason)
        if details:
            payload["details"] = dict(details)
        if audit:
            payload.update(dict(audit))
        row = self._event_locked(run_dir, manifest, "status_changed", payload)
        now = row["at"]
        manifest["status"] = status
        manifest["updated_at"] = now
        manifest["revision"] = int(manifest.get("revision") or 0) + 1
        if status == "running" and not manifest.get("started_at"):
            manifest["started_at"] = now
        if status in TERMINAL_STATUSES:
            manifest["terminal_at"] = now
            manifest["terminal"] = {"status": status, "reason": str(reason or "")}
            manifest["control"] = {}
            recap = dict(manifest.get("recap") or {})
            if recap.get("status") in (None, "not_due"):
                recap["status"] = "pending"
            manifest["recap"] = recap
        _atomic_json(run_dir / "manifest.json", manifest)
        return manifest

    def recover_clean_in_doubt(self, run_id: str, *, evidence: dict,
                               reason: str, actor: str) -> dict:
        """Terminalize a legacy ``in_doubt`` run with a provably clean tool ledger."""
        proof = dict(evidence or {})
        if not proof:
            raise ValueError("clean in_doubt recovery requires non-empty evidence")
        why = str(reason or "").strip()
        if not why:
            raise ValueError("clean in_doubt recovery requires a reason")
        recovered_by = self._control_actor(actor)
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            if str(manifest.get("status") or "") != "in_doubt":
                raise RunConflict(f"{run_id}: expected in_doubt")
            self._assert_terminalizable_locked(run_dir)
            return self._transition_locked(
                run_dir, manifest, "failed", expected="in_doubt", reason=why,
                details={"evidence": proof},
                audit={"control_action": "recover_clean_in_doubt",
                       "requested_by": recovered_by},
            )

    def transition(self, run_id: str, status: str, *, reason: str = "",
                   expected: str | set[str] | tuple[str, ...] | None = None,
                   details: dict | None = None) -> dict:
        """Atomically advance an ordinary reducer transition.

        Control-plane resume and reconciliation deliberately cannot be
        expressed through this generic method; they have dedicated audited
        operations below. Repeating an observed status remains idempotent.
        """
        if status not in RUN_STATUSES:
            raise ValueError(f"unknown run status {status!r}")
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            before = str(manifest.get("status") or "pending")
            if before == status:
                return manifest
            if before == "paused" and status == "running":
                raise InvalidTransition(f"{run_id}: use resume() for paused -> running")
            if before == "in_doubt":
                raise InvalidTransition(
                    f"{run_id}: use resolve_in_doubt() before leaving in_doubt")
            return self._transition_locked(
                run_dir, manifest, status, reason=reason,
                expected=expected, details=details,
            )

    @staticmethod
    def _control_actor(actor: str) -> str:
        value = str(actor or "").strip()
        if not value:
            raise ValueError("control actor must not be empty")
        return value

    @staticmethod
    def _expected_revision(manifest: dict, expected_revision: int | None) -> None:
        """Fail a stale control-plane mutation before it can change durable state."""
        if expected_revision is None:
            return
        try:
            expected = int(expected_revision)
        except (TypeError, ValueError) as exc:
            raise ValueError("expected_revision must be an integer") from exc
        observed = int(manifest.get("revision") or 0)
        if expected != observed:
            raise RunConflict(
                f"stale run revision: expected {expected}, found {observed}"
            )

    def request_pause(self, run_id: str, *, actor: str, reason: str = "",
                      expected_revision: int | None = None) -> dict:
        """Pause running/blocked work and journal who requested the control."""
        requested_by = self._control_actor(actor)
        why = str(reason or "").strip() or "pause requested"
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            self._expected_revision(manifest, expected_revision)
            before = str(manifest.get("status") or "pending")
            if before == "paused":
                pending = dict(manifest.get("control") or {})
                if pending.get("action") == "pause":
                    return manifest
                if pending:
                    raise RunConflict(
                        f"{run_id}: another control request is already pending")
                # A recovery pause has no owner-control provenance.  Recording
                # the later human pause matters even though the reducer status
                # itself is already ``paused``: transport/recovery workers must
                # not silently resume it.
                row = self._event_locked(run_dir, manifest, "control_requested", {
                    "action": "pause", "requested_by": requested_by, "reason": why,
                })
                manifest["control"] = {
                    "action": "pause", "requested_by": requested_by,
                    "reason": why, "requested_at": row["at"],
                }
                manifest["revision"] = int(manifest.get("revision") or 0) + 1
                manifest["updated_at"] = row["at"]
                _atomic_json(run_dir / "manifest.json", manifest)
                return manifest
            if before not in {"running", "blocked"}:
                raise InvalidTransition(f"{run_id}: cannot request pause from {before}")
            pending = dict(manifest.get("control") or {})
            if pending:
                raise RunConflict(
                    f"{run_id}: another control request is already pending")
            manifest["control"] = {
                "action": "pause", "requested_by": requested_by,
                "reason": why, "requested_at": _utc_now(),
            }
            return self._transition_locked(
                run_dir, manifest, "paused", expected=before,
                reason=why,
                audit={"control_action": "pause", "requested_by": requested_by},
            )

    def request_cancel(self, run_id: str, *, actor: str, reason: str = "",
                       expected_revision: int | None = None) -> dict:
        """Request cancellation and terminalize only after all calls are known.

        If a tool is still outstanding (or its receipt ledger is inconsistent),
        the request is persisted and the run is paused instead of lying that it
        is already cancelled. Calling this method again after reconciliation
        commits the terminal transition.
        """
        requested_by = self._control_actor(actor)
        why = str(reason or "").strip() or "cancellation requested"
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            self._expected_revision(manifest, expected_revision)
            before = str(manifest.get("status") or "pending")
            if before == "cancelled":
                return manifest
            if before in TERMINAL_STATUSES:
                raise InvalidTransition(f"{run_id}: cannot cancel terminal {before} run")
            desired = {
                "action": "cancel", "requested_by": requested_by,
                "reason": why,
            }
            pending = dict(manifest.get("control") or {})
            # An explicit cancellation supersedes an earlier pause.  It still
            # cannot override another pending cancellation with different
            # semantics or bypass an in-doubt tool outcome.
            if pending.get("action") == "pause":
                pending = {}
                manifest["control"] = {}
            if pending:
                observed = {key: pending.get(key) for key in desired}
                if observed != desired:
                    raise RunConflict(
                        f"{run_id}: another control request is already pending")
            ledger = self._tool_ledger_locked(run_dir)
            blockers = self._terminal_blockers(ledger)
            if any(blockers.values()) or before == "in_doubt":
                if not pending:
                    row = self._event_locked(run_dir, manifest, "control_requested", desired)
                    manifest["control"] = {**desired, "requested_at": row["at"]}
                if before in {"running", "blocked"}:
                    return self._transition_locked(
                        run_dir, manifest, "paused", expected=before,
                        reason="cancellation requested; waiting for durable tool outcomes",
                        details={key: value for key, value in blockers.items() if value},
                        audit={"control_action": "cancel_pending",
                               "requested_by": requested_by},
                    )
                if not pending:
                    manifest["revision"] = int(manifest.get("revision") or 0) + 1
                    manifest["updated_at"] = manifest["control"]["requested_at"]
                    _atomic_json(run_dir / "manifest.json", manifest)
                return manifest
            manifest["control"] = {}
            return self._transition_locked(
                run_dir, manifest, "cancelled", expected=before,
                reason=why,
                audit={"control_action": "cancel", "requested_by": requested_by},
            )

    def resume(self, run_id: str, *, actor: str, reason: str = "",
               expected_revision: int | None = None) -> dict:
        """Explicitly resume a paused run; never bypass ``in_doubt``.

        A stored pause request is cleared only here.  Automatic transport and
        process-recovery callers must first inspect ``requested_control`` and
        refrain from calling ``resume`` when a human pause is present.
        """
        requested_by = self._control_actor(actor)
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            self._expected_revision(manifest, expected_revision)
            before = str(manifest.get("status") or "pending")
            if before != "paused":
                raise InvalidTransition(f"{run_id}: resume requires paused, found {before}")
            pending = dict(manifest.get("control") or {})
            if pending.get("action") == "cancel":
                raise RunConflict(
                    f"{run_id}: cannot resume while control request is pending")
            if pending and pending.get("action") != "pause":
                raise RunConflict(
                    f"{run_id}: cannot resume while unknown control request is pending")
            manifest["control"] = {}
            return self._transition_locked(
                run_dir, manifest, "running", expected="paused",
                reason=reason or "resume requested",
                audit={
                    "control_action": "resume", "requested_by": requested_by,
                    "resumed_pause_requested_by": str(pending.get("requested_by") or ""),
                },
            )

    def mark_resume_stale(self, run_id: str, *, expected_revision: int,
                          progress: list[Any], previous_status: str) -> dict:
        """Durably arm the first phase of the automatic resume stale guard."""
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            self._expected_revision(manifest, expected_revision)
            before = str(manifest.get("status") or "")
            if before not in {"paused", "blocked"} or before != str(previous_status):
                raise RunConflict(f"{run_id}: stale guard observed {previous_status}, found {before}")
            old = dict(manifest.get("resume_stale_guard") or {})
            if (old.get("phase") == "warned"
                    and list(old.get("progress") or ()) == list(progress)
                    and old.get("previous_status") == before):
                return manifest
            row = self._event_locked(run_dir, manifest, "resume_stale_warned", {
                "previous_status": before, "progress": list(progress),
            })
            manifest["resume_stale_guard"] = {
                "phase": "warned", "warned_at": row["at"],
                "previous_status": before, "progress": list(progress),
            }
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = row["at"]
            _atomic_json(run_dir / "manifest.json", manifest)
            return manifest

    def close_resume_stale(self, run_id: str, *, expected_revision: int,
                           progress: list[Any]) -> dict:
        """Atomically close, or quarantine when unknown tool effects remain."""
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            self._expected_revision(manifest, expected_revision)
            guard = dict(manifest.get("resume_stale_guard") or {})
            before = str(manifest.get("status") or "")
            if (guard.get("phase") != "warned"
                    or list(guard.get("progress") or ()) != list(progress)
                    or guard.get("previous_status") != before):
                raise RunConflict(f"{run_id}: stale guard evidence changed")
            blockers = self._terminal_blockers(self._tool_ledger_locked(run_dir))
            unresolved = {key: value for key, value in blockers.items() if value}
            phase = "attention" if unresolved else "closed"
            target = before if unresolved else "cancelled"
            reason = ("automatic resume quarantined; durable tool outcomes need attention"
                      if unresolved else
                      "automatic resume stale guard confirmed no progress")
            event_kind = ("resume_stale_attention" if unresolved
                          else "resume_stale_closed")
            row = self._event_locked(run_dir, manifest, event_kind, {
                "from_status": before, "to_status": target, "reason": reason,
                "details": {"reversible": True, "previous_status": before, **unresolved},
                "previous_status": before,
                "progress": list(progress),
                **({"blockers": unresolved} if unresolved else {}),
                "requested_by": "system:durable-resume",
            })
            now = row["at"]
            manifest["resume_stale_guard"] = {
                **guard, "phase": phase,
                ("attention_at" if unresolved else "closed_at"): now,
                **({"blockers": unresolved} if unresolved else {}),
            }
            if not unresolved:
                manifest["status"] = "cancelled"
                manifest["terminal_at"] = now
                manifest["terminal"] = {"status": "cancelled", "reason": reason}
                manifest["control"] = {}
                recap = dict(manifest.get("recap") or {})
                if recap.get("status") in (None, "not_due"):
                    recap["status"] = "pending"
                manifest["recap"] = recap
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = now
            _atomic_json(run_dir / "manifest.json", manifest)
            if not unresolved:
                self._cache_settled(run_id, run_dir / "manifest.json", reversible=True)
            return manifest

    def authorize_resume(self, run_id: str, *, actor: str, reason: str = "",
                         expected_revision: int | None = None) -> dict:
        """Release an explicit pause for the exact recovery executor.

        ``resume()`` is retained for callers that already own an execution
        worker.  A web control surface does not own one: changing the manifest
        to ``running`` there would create an orphan.  This method instead
        leaves the run paused, clears only the matching pause request and
        journals an auditable authorization.  :mod:`run_resume` can then claim
        the normal revision/event-seq lease and start effects exactly once.
        """
        requested_by = self._control_actor(actor)
        why = str(reason or "").strip() or "resume requested"
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            self._expected_revision(manifest, expected_revision)
            before = str(manifest.get("status") or "pending")
            guard = dict(manifest.get("resume_stale_guard") or {})
            guard_phase = str(guard.get("phase") or "")
            guard_owned = guard_phase in {"warned", "attention", "closed"}
            if guard_phase == "attention":
                blockers = self._terminal_blockers(self._tool_ledger_locked(run_dir))
                unresolved = {key: value for key, value in blockers.items() if value}
                if unresolved:
                    # Authorization is not evidence that an uncertain effect did or did
                    # not happen. Move the patient onto the existing explicit
                    # reconciliation rail, but retain attention: only durable receipts
                    # can make a later authorization executable.
                    if before not in {"paused", "blocked"}:
                        raise InvalidTransition(
                            f"{run_id}: stale attention reconciliation requires "
                            f"paused or blocked, found {before}"
                        )
                    row = self._event_locked(run_dir, manifest, "status_changed", {
                        "from_status": before, "to_status": "in_doubt",
                        "reason": "explicit resume requires durable tool reconciliation",
                        "details": {
                            "previous_status": before,
                            "resume_requested_reason": why,
                            **unresolved,
                        },
                        "control_action": "resume_stale_reconcile_required",
                        "requested_by": requested_by,
                    })
                    manifest["status"] = "in_doubt"
                    manifest["resume_stale_guard"] = {
                        **guard,
                        "phase": "attention",
                        "reconciliation_requested_at": row["at"],
                        "reconciliation_requested_by": requested_by,
                        "blockers": unresolved,
                    }
                    manifest["revision"] = int(manifest.get("revision") or 0) + 1
                    manifest["updated_at"] = row["at"]
                    _atomic_json(run_dir / "manifest.json", manifest)
                    return manifest
            if before == "cancelled" and guard_phase == "closed":
                previous = str(guard.get("previous_status") or "paused")
                if previous not in {"paused", "blocked"}:
                    raise RunConflict(f"{run_id}: invalid stale guard previous status")
                # The ordinary executor can only CAS-claim a paused run.  Reopening to
                # ``blocked`` would audit success but plan a permanent noop, so both
                # guard-owned terminal shapes return through the same executable gate.
                row = self._event_locked(run_dir, manifest, "resume_stale_reopened", {
                    "from_status": "cancelled", "to_status": "paused",
                    "reason": why,
                    "requested_by": requested_by,
                    "reopened_stale_guard": True,
                    "previous_status": previous,
                })
                manifest["status"] = "paused"
                manifest["terminal_at"] = ""
                manifest["terminal"] = {}
                manifest["recap"] = {"status": "not_due"}
                manifest["control"] = {}
                manifest["resume_stale_guard"] = {}
                manifest["revision"] = int(manifest.get("revision") or 0) + 1
                manifest["updated_at"] = row["at"]
                _atomic_json(run_dir / "manifest.json", manifest)
                self._uncache_settled(run_id)
                return manifest
            if before == "blocked" and guard_phase == "attention":
                # Attention is a reversible quarantine, not an ordinary task blocker.
                # Preserve unresolved ledger evidence but expose the paused CAS gate so
                # the audited authorization can actually reach the recovery executor.
                self._event_locked(run_dir, manifest, "status_changed", {
                    "from_status": "blocked", "to_status": "paused",
                    "reason": "explicitly released automatic stale-guard quarantine",
                    "control_action": "resume_stale_reopen",
                    "requested_by": requested_by,
                    "details": {"previous_status": "blocked"},
                })
                manifest["status"] = "paused"
                before = "paused"
            if before != "paused":
                raise InvalidTransition(
                    f"{run_id}: authorize_resume requires paused, found {before}"
                )
            if guard_owned:
                # Cleared in the same revision as the authorization boundary below.
                manifest["resume_stale_guard"] = {}
            pending = dict(manifest.get("control") or {})
            if pending.get("action") == "cancel":
                raise RunConflict(
                    f"{run_id}: cannot resume while cancellation is pending"
                )
            if pending and pending.get("action") != "pause":
                raise RunConflict(
                    f"{run_id}: cannot resume while unknown control request is pending"
                )
            row = self._event_locked(run_dir, manifest, "resume_authorized", {
                "requested_by": requested_by,
                "reason": why,
                "paused_by": str(pending.get("requested_by") or ""),
            })
            manifest["control"] = {}
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = row["at"]
            _atomic_json(run_dir / "manifest.json", manifest)
            return manifest

    def claim_resume(self, run_id: str, *, expected_revision: int,
                     expected_event_seq: int, actor: str,
                     reason: str = "") -> dict:
        """Atomically claim one recovery-planned automatic resume.

        The planner binds its evidence to both the manifest revision and the
        append-only event cursor.  The executor must echo both values here.
        Any intervening event, owner control, or status change makes the plan
        stale and therefore incapable of starting effects.

        This is deliberately separate from :meth:`resume`: an explicit owner
        may clear an owner pause, while a recovery executor may only claim a
        control-free recovery pause.
        """
        claimed_by = self._control_actor(actor)
        try:
            revision = int(expected_revision)
            event_seq = int(expected_event_seq)
        except (TypeError, ValueError) as exc:
            raise ValueError("resume claim cursors must be integers") from exc
        if revision < 1 or event_seq < 0:
            raise ValueError("resume claim cursors are out of range")

        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            observed_revision = int(manifest.get("revision") or 0)
            observed_event_seq = int(manifest.get("event_seq") or 0)
            if (observed_revision != revision
                    or observed_event_seq != event_seq):
                raise RunConflict(
                    f"{run_id}: stale resume plan; expected "
                    f"revision/event_seq {revision}/{event_seq}, found "
                    f"{observed_revision}/{observed_event_seq}")
            before = str(manifest.get("status") or "pending")
            if before != "paused":
                raise RunConflict(
                    f"{run_id}: stale resume plan; expected paused, found {before}")
            pending = dict(manifest.get("control") or {})
            if pending:
                raise RunConflict(
                    f"{run_id}: automatic resume forbidden while control is pending")
            return self._transition_locked(
                run_dir, manifest, "running", expected="paused",
                reason=reason or "recovery resume claimed",
                audit={
                    "control_action": "resume_claim",
                    "requested_by": claimed_by,
                    "planned_revision": revision,
                    "planned_event_seq": event_seq,
                },
            )

    def claim_transport_reconcile(self, run_id: str, *, expected_revision: int,
                                  expected_event_seq: int, actor: str,
                                  reason: str = "") -> dict:
        """CAS-claim one local transport handoff without resuming model work.

        The claim is an append-only cursor change, not a status transition.  It
        prevents a stale transport plan from queueing bytes after an owner
        control or another reconciler changed the run.  Telegram send paths
        still consult the run status before crossing the external boundary.
        """

        claimed_by = self._control_actor(actor)
        try:
            revision = int(expected_revision)
            event_seq = int(expected_event_seq)
        except (TypeError, ValueError) as exc:
            raise ValueError("transport claim cursors must be integers") from exc
        if revision < 1 or event_seq < 0:
            raise ValueError("transport claim cursors are out of range")
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            observed_revision = int(manifest.get("revision") or 0)
            observed_event_seq = int(manifest.get("event_seq") or 0)
            if (observed_revision != revision
                    or observed_event_seq != event_seq):
                raise RunConflict(
                    f"{run_id}: stale transport plan; expected "
                    f"revision/event_seq {revision}/{event_seq}, found "
                    f"{observed_revision}/{observed_event_seq}")
            status = str(manifest.get("status") or "pending")
            if status not in {"paused", "blocked", "in_doubt"}:
                raise RunConflict(
                    f"{run_id}: transport reconcile cannot claim status {status}")
            if manifest.get("control"):
                raise RunConflict(
                    f"{run_id}: transport reconcile forbidden while control is pending")
            row = self._event_locked(
                run_dir, manifest, "transport_reconcile_claimed", {
                    "control_action": "transport_reconcile_claim",
                    "requested_by": claimed_by,
                    "reason": str(reason or "transport handoff claimed"),
                    "planned_revision": revision,
                    "planned_event_seq": event_seq,
                },
            )
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = row["at"]
            _atomic_json(run_dir / "manifest.json", manifest)
            return manifest

    def resolve_in_doubt(self, run_id: str, call_id: str, outcome: str, *,
                         evidence: dict, reason: str, actor: str) -> dict:
        """Reconcile one uncertain call from explicit evidence.

        Every outstanding call needs a ``completed``, ``failed`` or
        ``not_applied`` receipt. Once the final call is reconciled the run moves
        to ``paused``; execution still requires a separately audited
        :meth:`resume`.
        """
        call = str(call_id or "").strip()
        if not call:
            raise ValueError("call_id must not be empty")
        resolved_as = str(outcome or "").strip()
        if resolved_as not in TOOL_RESOLUTION_OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(TOOL_RESOLUTION_OUTCOMES)}")
        proof = dict(evidence or {})
        if not proof:
            raise ValueError("in_doubt resolution requires non-empty evidence")
        why = str(reason or "").strip()
        if not why:
            raise ValueError("in_doubt resolution requires a reason")
        resolved_by = self._control_actor(actor)
        semantic = {
            "call_id": call, "outcome": resolved_as, "evidence": proof,
            "reason": why, "resolved_by": resolved_by,
        }
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            prior = None
            for row in self._iter_events_reverse(run_dir):
                if row.get("kind") == "tool_reconciled" and row.get("call_id") == call:
                    prior = row
                    break
            if prior is not None:
                observed = {key: prior.get(key) for key in semantic}
                if observed != semantic:
                    raise RunConflict(
                        f"{run_id}: call {call} already has a different reconciliation")
                if str(manifest.get("status") or "") != "in_doubt":
                    return manifest

            if str(manifest.get("status") or "") != "in_doubt":
                raise InvalidTransition(
                    f"{run_id}: reconciliation requires in_doubt, "
                    f"found {manifest.get('status')}")
            ledger = self._tool_ledger_locked(run_dir)
            blockers = self._terminal_blockers(ledger)
            if blockers["unknown_result_call_ids"] or blockers["conflicting_start_call_ids"]:
                raise RunConflict(
                    f"{run_id}: tool ledger is inconsistent; blockers={blockers}")
            if prior is None:
                started = (ledger.get("outstanding") or {}).get(call)
                if started is None:
                    raise RunConflict(f"{run_id}: call {call} is not outstanding")
                self._event_locked(run_dir, manifest, "tool_reconciled", {
                    **semantic, "tool": str(started.get("tool") or ""),
                    "side_effect": started.get("side_effect"),
                    "idempotency_key": str(started.get("idempotency_key") or ""),
                })

            after = self._tool_ledger_locked(run_dir)
            remaining = sorted((after.get("outstanding") or {}).keys())
            if not remaining:
                return self._transition_locked(
                    run_dir, manifest, "paused", expected="in_doubt",
                    reason="all uncertain tool outcomes explicitly reconciled",
                    details={"resolved_call_id": call, "outcome": resolved_as},
                    audit={"control_action": "resolve_in_doubt",
                           "requested_by": resolved_by},
                )
            if prior is not None:
                return manifest
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = _utc_now()
            _atomic_json(run_dir / "manifest.json", manifest)
            return manifest

    def commit_linked_end(self, run_id, expected, control, finish):
        """Linearize only the local note_finished write, never an arbitrary tool.

        The caller holds the card lock. Do not wait for the Forge control
        lock under the run lock and do not call the run manager from finish.
        """
        import step_control
        import work_return
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            current = self._manifest_locked(run_dir)
            if (current.get("status") != "running" or current.get("control")
                    or any(current.get(k) != expected.get(k) for k in ("revision", "event_seq"))):
                raise RunConflict("linked run changed before closing")
            fd = os.open(control.with_name("control.lock"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if not _try_advisory_lock(fd):
                    raise RunConflict("Forge control is changing")
                try:
                    if (not work_return._switches_open(self.base, control)
                            or step_control.requested(run_id, self.base)):
                        raise RunConflict("linked closing withheld by external control")
                    return finish()
                finally:
                    _release_advisory_lock(fd)
            finally:
                os.close(fd)

    def start_tool(self, run_id: str, call_id: str, name: str, args: dict | None = None,
                   *, side_effect: bool | None = None, idempotency_key: str = "") -> dict:
        payload: dict[str, Any] = {
            "call_id": str(call_id), "tool": str(name), "args": dict(args or {}),
        }
        if side_effect is not None:
            payload["side_effect"] = bool(side_effect)
            payload["idempotent"] = bool(idempotency_key) or not bool(side_effect)
        if idempotency_key:
            payload["idempotency_key"] = str(idempotency_key)
        if not payload["call_id"]:
            raise ValueError("call_id must not be empty")
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            current_status = str(manifest.get("status") or "pending")
            if current_status in TERMINAL_STATUSES or current_status in {"paused", "in_doubt"}:
                raise InvalidTransition(
                    f"{run_id}: cannot start a tool while run is {current_status}")
            if (manifest.get("control") or {}).get("action"):
                raise RunConflict(f"{run_id}: cannot start a tool with pending control request")
            for row in self._iter_events_reverse(run_dir):
                if row.get("kind") != "tool_started" or row.get("call_id") != payload["call_id"]:
                    continue
                if (name == "end_turn" and (manifest.get("context") or {}).get("kind") == "task_window"
                        and str((manifest.get("context") or {}).get("goal") or "").startswith("forge-event: code-")):
                    raise RunConflict(f"{run_id}: linked end_turn {call_id} already started")
                observed = {key: row.get(key) for key in payload}
                if observed != payload:
                    raise RunConflict(
                        f"{run_id}: call_id {payload['call_id']} already started differently")
                return row
            row = self._event_locked(run_dir, manifest, "tool_started", payload)
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = row["at"]
            _atomic_json(run_dir / "manifest.json", manifest)
            return row

    @staticmethod
    def _inline_text(text: str, budget: int) -> dict:
        if budget == 0:  # Private replay payload: retain the full artifact, not a preview.
            return {"head": "", "tail": "", "truncated": bool(text), "omitted_chars": len(text)}
        budget = max(128, int(budget))
        if len(text) <= budget:
            return {"head": text, "tail": "", "truncated": False, "omitted_chars": 0}
        head_len = max(1, int(budget * 0.62))
        tail_len = max(1, budget - head_len)
        return {
            "head": text[:head_len],
            "tail": text[-tail_len:],
            "truncated": True,
            "omitted_chars": len(text) - head_len - tail_len,
        }

    def store_result(self, run_id: str, value: str | bytes, *, call_id: str = "",
                     name: str = "result", media_type: str = "text/plain; charset=utf-8",
                     inline_chars: int = 2000, event_kind: str = "tool_result",
                     idempotent: bool = False,
                     metadata: dict[str, Any] | None = None) -> dict:
        """Persist a full result and return a compact, hash-addressed ``ResultRef``."""
        payload = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        text_value = value if isinstance(value, str) else None
        digest = _sha256(payload)
        normalized_metadata: dict[str, Any] | None = None
        if metadata is not None:
            if not isinstance(metadata, dict):
                raise TypeError("result metadata must be a JSON object")
            try:
                encoded_metadata = json.dumps(
                    metadata, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"), allow_nan=False,
                )
                normalized_metadata = json.loads(encoded_metadata)
            except (TypeError, ValueError) as exc:
                raise ValueError("result metadata must be strict JSON") from exc
            if len(encoded_metadata.encode("utf-8")) > 1024 * 1024:
                raise ValueError("result metadata exceeds 1 MiB")
        if idempotent and not call_id:
            raise ValueError("idempotent result requires call_id")
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            if idempotent:
                for row in self._iter_events_reverse(run_dir):
                    if (row.get("kind") != event_kind
                            or row.get("call_id") != str(call_id)
                            or row.get("name") != str(name)):
                        continue
                    ref = dict(row.get("result") or {})
                    if str(ref.get("sha256") or "") != digest:
                        raise RunConflict(
                            f"{run_id}: receipt {call_id}/{name} already has different content")
                    observed_metadata = (row.get("metadata")
                                         if "metadata" in row else None)
                    if observed_metadata != normalized_metadata:
                        raise RunConflict(
                            f"{run_id}: receipt {call_id}/{name} already has "
                            "different metadata")
                    return ref
            seq = max(int(manifest.get("result_seq") or 0),
                      self._max_numbered_file(run_dir / "results")) + 1
            suffix = ".log" if text_value is not None else ".bin"
            filename = f"{seq:04d}-{_slug(name, 'result')}{suffix}"
            path = run_dir / "results" / filename
            _atomic_bytes(path, payload)
            ref: dict[str, Any] = {
                "schema": RESULT_SCHEMA,
                "run_id": run_id,
                "result_id": f"result-{seq:04d}",
                "path": f"results/{filename}",
                "sha256": digest,
                "size": len(payload),
                "media_type": str(media_type or "application/octet-stream"),
                "encoding": "utf-8" if text_value is not None else None,
                "line_count": (len(text_value.splitlines()) if text_value is not None else None),
                "inline": (self._inline_text(text_value, inline_chars)
                           if text_value is not None else {
                               "head_base64": base64.b64encode(payload[:96]).decode("ascii"),
                               "tail_base64": base64.b64encode(
                                   payload[-96:] if len(payload) > 96 else b""
                               ).decode("ascii"),
                               "truncated": len(payload) > 192,
                           }),
            }
            if call_id and event_kind == "tool_result":
                # A current receipt carries its call identity independently of the WAL envelope.
                # Historical refs lack this field; do not backfill their immutable bytes.
                ref["call_id"] = str(call_id)
            if (normalized_metadata or {}).get('projection') == 'memory_navigate':
                # A cursor of an explicit memory lookup is another view of it,
                # not a new independent run source for general recall.
                ref['projection'] = 'memory_navigate'
            event_data: dict[str, Any] = {"result": ref, "name": str(name)}
            if call_id:
                event_data["call_id"] = str(call_id)
            if normalized_metadata is not None:
                event_data["metadata"] = normalized_metadata
            self._event_locked(run_dir, manifest, event_kind, event_data)
            manifest["result_seq"] = seq
            manifest["updated_at"] = _utc_now()
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            _atomic_json(run_dir / "manifest.json", manifest)
            return ref

    def _result_path(self, run_id: str, result: str, *,
                     deadline_monotonic: float | None = None,
                     validated_ref: dict | None = None) -> tuple[Path, dict]:
        run_dir = self._find(run_id)
        # Keep the lexical run-local path. Resolving it here would follow a
        # symlinked results ancestor before the descriptor-safe open.
        results = run_dir / "results"
        value = str(result or "").strip().replace("\\", "/")
        match = re.fullmatch(r"result-(\d{1,12})", value)
        if match:
            ref = validated_ref or self._result_ref(
                run_dir, run_id, f"result-{int(match.group(1)):04d}",
                deadline_monotonic=deadline_monotonic,
            )
            return self._result_path(
                run_id, ref["path"], deadline_monotonic=deadline_monotonic,
                validated_ref=ref,
            )
        if value.startswith("results/"):
            value = value[len("results/"):]
        name = re.fullmatch(r"(\d{4,12})-[A-Za-z0-9_.-]+\.(?:log|bin)", value)
        ref = validated_ref or {}
        if name and validated_ref is None:
            ref = self._result_ref(
                run_dir, run_id, f"result-{int(name.group(1)):04d}",
                f"results/{value}", allow_missing=True,
                deadline_monotonic=deadline_monotonic,
            )
        # Opening and validating the complete path is deliberately deferred to
        # read_result(), which keeps one descriptor pinned for fstat, hashing and
        # cursor reads.  Path.exists/is_file/resolve here would be both racy and
        # capable of following a replaced results ancestor.
        return results / value, ref

    def _result_ref(self, run_dir: Path, run_id: str, result_id: str,
                    source_path: str | None = None, *, allow_missing: bool = False,
                    deadline_monotonic: float | None = None) -> dict:
        """Find a ResultRef in exactly the manifest-published WAL prefix."""
        manifest = _read_json_strict(run_dir / "manifest.json")
        published = manifest.get("event_seq")
        if type(published) is not int or published < 0:
            raise RunError(f"invalid published event cursor: {run_id}")
        selected: dict | None = None
        selected_path: str | None = None
        count = 0
        rows = self._iter_events(
            run_dir, strict=True, strict_json=True,
            deadline_monotonic=deadline_monotonic,
        )
        for row in itertools.islice(rows, published):
            count += 1
            if type(row.get("seq")) is not int or row["seq"] != count:
                raise RunError(f"event WAL published prefix is not contiguous: {run_id}")
            if "result" not in row:
                continue
            ref = row["result"]
            if not isinstance(ref, dict) or ref.get("schema") != RESULT_SCHEMA:
                raise RunError(f"invalid ResultRef: {run_id}")
            rid, path = ref.get("result_id"), ref.get("path")
            if (ref.get("run_id") != run_id
                    or not isinstance(rid, str)
                    or re.fullmatch(r"result-[0-9]{4,12}", rid) is None
                    or not isinstance(path, str)
                    or re.fullmatch(r"results/[0-9]{4,12}-[A-Za-z0-9_.-]+\.(?:log|bin)", path) is None
                    or int(rid[7:]) < 1
                    or int(path.split("/")[1].split("-")[0]) != int(rid[7:])
                    or type(ref.get("size")) is not int or ref["size"] < 0
                    or not isinstance(ref.get("sha256"), str)
                    or re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]) is None):
                raise RunError(f"invalid ResultRef: {run_id}")
            requested_number = int(result_id[7:])
            source_number = (int(source_path.split("/")[1].split("-")[0])
                             if source_path is not None else None)
            # Treat alternate zero-padding as the same durable identity; it must
            # not be usable to hide an id/path collision from a targeted lookup.
            relevant = (int(rid[7:]) == requested_number
                        or (source_number is not None
                            and int(path.split("/")[1].split("-")[0]) == source_number))
            if relevant:
                identity = (rid, path, ref["sha256"], ref["size"])
                if selected is not None:
                    previous = (selected["result_id"], selected["path"],
                                selected["sha256"], selected["size"])
                    if previous != identity:
                        raise RunConflict(f"conflicting ResultRefs: {run_id}/{rid}")
                selected = ref
                selected_path = path
        if count != published:
            raise RunError(f"event WAL is truncated before published cursor: {run_id}")
        if allow_missing and selected_path != source_path:
            return {}
        if selected is None or (source_path is not None and selected["path"] != source_path):
            raise RunError(f"result has no matching ResultRef: {run_id}/{result_id}")
        return dict(selected)

    def _archived_result_path(self, run_id: str, result: str, *,
                              deadline_monotonic: float | None = None,
                              validated_ref: dict | None = None,
                              ) -> tuple[bytes, ArchiveLocator]:
        """Resolve one absent hot body through its strict deterministic sidecar."""
        run_dir = self._find(run_id)
        value = str(result or "").strip().replace("\\", "/")
        match = re.fullmatch(r"result-(\d{1,12})", value)
        if match:
            result_id = f"result-{int(match.group(1)):04d}"
        else:
            if value.startswith("results/"):
                value = value[len("results/"):]
            name = re.fullmatch(r"(\d{1,12})-[A-Za-z0-9_.-]+\.(?:log|bin)", value)
            if name is None or int(name.group(1)) < 1:
                raise RunNotFound(f"{run_id}/{result}")
            result_id = f"result-{int(name.group(1)):04d}"
        locator_dir = run_dir / "archive-locators"
        sidecar = locator_dir / f"{result_id}.json"
        try:
            locator = ArchiveLocator.from_dict(
                _read_json_strict_nofollow(locator_dir, f"{result_id}.json",
                                           trusted_root=self.root)
            )
        except RunNotFound:
            raise RunNotFound(f"{run_id}/{result}") from None
        except ContractError as exc:
            raise RunError(f"invalid archive locator {sidecar}: {exc}") from exc
        if locator.run_id != run_id or locator.evidence_id != result_id:
            raise RunError("archive locator does not match requested run/result")
        if not match and locator.source_path != f"results/{value}":
            raise RunError("archive locator does not match requested result path")
        ref = validated_ref or self._result_ref(
            run_dir, run_id, result_id, locator.source_path,
            deadline_monotonic=deadline_monotonic,
        )
        if ref.get("path") != locator.source_path:
            raise RunError("archive locator does not match durable ResultRef path")
        if ref.get("sha256") != locator.body_sha256 or ref.get("size") != locator.body_size:
            raise RunError("archive locator does not match durable ResultRef checksum/size")
        if self.archive_root is None:
            raise ArchivedResultUnavailable(locator, "archive root is not configured")
        _check_read_deadline(deadline_monotonic, "archived result evidence")
        path = locator.resolve(self.archive_root)
        try:
            relative = path.relative_to(self.archive_root)
            cursor = self.archive_root
            for part in relative.parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise RunError("archive object path contains a symlink")
        except ValueError as exc:
            raise RunError("archive object escaped configured root") from exc
        try:
            path = locator.verify(self.archive_root)
        except ContractError as exc:
            raise ArchivedResultUnavailable(locator, str(exc)) from exc
        _check_read_deadline(deadline_monotonic, "archived result evidence")
        return path, locator

    def read_result(self, run_id: str, result: str, *, byte_offset: int = 0,
                    byte_limit: int = 65536, line_start: int | None = None,
                    line_count: int | None = None, verify_sha256: bool = True,
                    deadline_monotonic: float | None = None) -> dict:
        """Read a byte or one-based line cursor from an externalised result.

        Ordinary callers receive the historical per-call SHA-256 projection.
        Recovery reconstruction passes ``verify_sha256=False`` and verifies the
        one completely assembled, bounded payload against its durable ResultRef.
        That avoids hashing the whole file once per cursor page while retaining
        end-to-end tamper detection.  Optional deadline checks bound both cursor
        I/O and the legacy full-file verification path.
        """
        if not isinstance(verify_sha256, bool):
            raise TypeError("verify_sha256 must be a boolean")
        _check_read_deadline(deadline_monotonic, "result evidence")
        locator: ArchiveLocator | None = None
        payload: bytes | None = None
        hot_stream = None
        stack = contextlib.ExitStack()
        try:
            path, hot_ref = self._result_path(
                run_id, result, deadline_monotonic=deadline_monotonic,
            )
            try:
                hot_stream = stack.enter_context(safe_evidence_stream(path))
            except EvidenceNotFound:
                raise _HotResultAbsent(f"{run_id}/{result}", hot_ref) from None
            except ContractError as exc:
                raise RunConflict(f"unsafe result body {run_id}/{result}: {exc}") from exc
        except _HotResultAbsent as absent:
            stack.close()
            path, locator = self._archived_result_path(
                run_id, result, deadline_monotonic=deadline_monotonic,
                validated_ref=absent.ref or None,
            )
            payload = path
        try:
            size = len(payload) if payload is not None else os.fstat(hot_stream.fileno()).st_size
            common = {
                "run_id": run_id,
                "path": locator.source_path if locator is not None else f"results/{path.name}",
                "size": size,
            }
            if hot_ref.get('projection') == 'memory_navigate':
                common['projection'] = 'memory_navigate'
            if verify_sha256:
                if locator is not None:
                    common["sha256"] = locator.body_sha256
                else:
                    digest = hashlib.sha256()
                    hot_stream.seek(0)
                    while True:
                        _check_read_deadline(deadline_monotonic, "file evidence")
                        block = hot_stream.read(1024 * 1024)
                        if not block:
                            break
                        digest.update(block)
                    common["sha256"] = digest.hexdigest()
            if line_start is not None:
                start = max(1, int(line_start))
                count = max(1, min(1000, int(line_count if line_count is not None else 200)))
                selected: list[str] = []
                eof = True
                if payload is not None:
                    stream = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8", errors="replace")
                else:
                    hot_stream.seek(0)
                    # Do not let TextIOWrapper close the pinned descriptor owned by
                    # ExitStack; detach it after cursoring.
                    stream = io.TextIOWrapper(hot_stream, encoding="utf-8", errors="replace")
                try:
                    for number, line in enumerate(stream, 1):
                        if number % 256 == 1:
                            _check_read_deadline(deadline_monotonic, "result evidence")
                        if number < start:
                            continue
                        if len(selected) >= count:
                            eof = False
                            break
                        selected.append(line)
                finally:
                    if payload is None:
                        stream.detach()
                    else:
                        stream.close()
                _check_read_deadline(deadline_monotonic, "result evidence")
                next_line = start + len(selected)
                return {
                    **common, "mode": "lines", "line_start": start,
                    "line_count": len(selected), "next_line": next_line,
                    "eof": eof, "text": "".join(selected),
                }
            offset = max(0, int(byte_offset))
            limit = max(1, min(4 * 1024 * 1024, int(byte_limit or 65536)))
            stream = io.BytesIO(payload) if payload is not None else hot_stream
            stream.seek(min(offset, size))
            chunk = stream.read(limit)
            _check_read_deadline(deadline_monotonic, "result evidence")
            next_offset = offset + len(chunk)
            return {
                **common, "mode": "bytes", "offset": offset, "bytes": len(chunk),
                "next_offset": next_offset, "eof": next_offset >= size,
                "data_base64": base64.b64encode(chunk).decode("ascii"),
                "text": chunk.decode("utf-8", "replace"),
            }
        finally:
            stack.close()

    def store_artifact(
        self,
        run_id: str,
        value: str | Path | bytes,
        *,
        name: str = "artifact",
        media_type: str = "application/octet-stream",
        idempotency_key: str = "",
        expected_sha256: str = "",
        expected_size: int | None = None,
    ) -> dict:
        """Persist an artifact without loading file-backed values into memory.

        ``idempotency_key`` binds one durable artifact receipt to exact content
        and metadata.  File-backed idempotent callers provide the hash and size
        they already trust, allowing a retry to return the receipt before doing
        another large copy.
        """
        source: Path | None = None
        payload: bytes | None = None
        if isinstance(value, Path):
            source = value
            if name == "artifact":
                name = value.name
        elif isinstance(value, str):
            payload = value.encode("utf-8")
        else:
            payload = bytes(value)

        normalized_name = str(name)
        normalized_media_type = str(media_type or "application/octet-stream")
        key = str(idempotency_key or "")
        if key and (len(key) > 512 or any(not char.isprintable() for char in key)):
            raise ValueError("artifact idempotency_key must be at most 512 printable characters")
        expected_digest = str(expected_sha256 or "").lower()
        if expected_digest and not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
            raise ValueError("expected_sha256 must be a lowercase SHA-256 digest")
        if (expected_size is not None
                and (not isinstance(expected_size, int)
                     or isinstance(expected_size, bool) or expected_size < 0)):
            raise ValueError("expected_size must be a non-negative integer")
        normalized_expected_size = expected_size

        known_digest = _sha256(payload) if payload is not None else expected_digest
        known_size = len(payload) if payload is not None else normalized_expected_size
        if payload is not None:
            if expected_digest and expected_digest != known_digest:
                raise RunConflict("artifact content differs from expected_sha256")
            if normalized_expected_size is not None and normalized_expected_size != known_size:
                raise RunConflict("artifact content differs from expected_size")
        elif key and (not expected_digest or normalized_expected_size is None):
            raise ValueError(
                "idempotent file artifact requires expected_sha256 and expected_size"
            )

        run_dir = self._find(run_id)
        artifacts_dir = run_dir / "artifacts"
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            if key:
                for row in self._iter_events_reverse(run_dir, strict=True):
                    if (row.get("kind") != "artifact_created"
                            or row.get("idempotency_key") != key):
                        continue
                    ref = dict(row.get("artifact") or {})
                    observed = (
                        str(ref.get("sha256") or ""), int(ref.get("size") or 0),
                        str(ref.get("name") or ""), str(ref.get("media_type") or ""),
                    )
                    expected = (
                        str(known_digest or ""), int(known_size or 0),
                        normalized_name, normalized_media_type,
                    )
                    if observed != expected:
                        raise RunConflict(
                            f"{run_id}: artifact idempotency key already has different content"
                        )
                    relative = Path(str(ref.get("path") or ""))
                    stored = (run_dir / relative).resolve()
                    try:
                        stored.relative_to(artifacts_dir.resolve())
                    except ValueError as exc:
                        raise RunConflict("artifact receipt escapes its run directory") from exc
                    if not stored.is_file() or stored.stat().st_size != expected[1]:
                        raise RunConflict("artifact receipt points to missing or truncated content")
                    return ref

            staged: Path | None = None
            try:
                if source is not None:
                    staged, digest, size = _stage_file_copy(artifacts_dir, source)
                else:
                    assert payload is not None
                    digest, size = str(known_digest), int(known_size or 0)
                if expected_digest and digest != expected_digest:
                    raise RunConflict(
                        f"artifact hash mismatch: expected {expected_digest}, got {digest}"
                    )
                if normalized_expected_size is not None and size != normalized_expected_size:
                    raise RunConflict(
                        f"artifact size mismatch: expected {normalized_expected_size}, got {size}"
                    )

                seq = max(int(manifest.get("artifact_seq") or 0),
                          self._max_numbered_file(artifacts_dir)) + 1
                filename = f"{seq:04d}-{digest[:12]}-{_slug(normalized_name, 'artifact')}"
                path = artifacts_dir / filename
                if staged is not None:
                    os.replace(staged, path)
                    staged = None
                    _chmod(path, 0o600)
                else:
                    _atomic_bytes(path, payload)
                ref = {
                    "schema": ARTIFACT_SCHEMA,
                    "run_id": run_id,
                    "artifact_id": f"artifact-{seq:04d}",
                    "path": f"artifacts/{filename}",
                    "sha256": digest,
                    "size": size,
                    "media_type": normalized_media_type,
                    "name": normalized_name,
                }
                event = {"artifact": ref}
                if key:
                    event["idempotency_key"] = key
                self._event_locked(run_dir, manifest, "artifact_created", event)
                manifest["artifact_seq"] = seq
                manifest["updated_at"] = _utc_now()
                manifest["revision"] = int(manifest.get("revision") or 0) + 1
                _atomic_json(run_dir / "manifest.json", manifest)
                return ref
            finally:
                if staged is not None:
                    try:
                        staged.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _trailing_status_flips_locked(self, run_dir: Path) -> int:
        """Сколько событий подряд в ХВОСТЕ журнала — только смены статуса.

        Подпись качелей. `recover()` уводит `running` в `paused`, резюмер возвращает
        обратно, и так по кругу: работы нет, а журнал растёт двумя событиями за оборот.
        04.08 один ход отвечал человеку в комнате и провёл так четыре с половиной часа —
        230 оборотов, 460 из 479 событий. Ни счётчика, ни эскалации, ни жалобы: снаружи
        это выглядело как «ход идёт».
        """
        flips = 0
        for row in self._iter_events_reverse(run_dir):
            if row.get("kind") != "status_changed":
                break
            flips += 1
            if flips >= RECOVERY_FLAP_LIMIT:
                break
        return flips

    def settled_without_work(self, run_id: str, *, live: set[str] | None) -> bool:
        """Прогон решён и восстанавливать у него нечего — можно пропустить без замка.

        26.09 (профиль бута): `recover` и пост-восстановление на КАЖДОМ старте брали замок и
        полностью разбирали манифест каждого из ~8,5 тыс. прогонов — все терминальные; бут
        ждал этого десяток минут. Решённость — та же, что у `live_run_ids` (терминальность
        поглощающая, манифест покрывает весь WAL); сверх неё смотрится сырой манифест: у
        итога не висит продвижение (running/pending) и итог записан вместе с RECAP.md.
        Любая осечка — «не знаю», прогон идёт прежним путём под замком."""
        if live is None or run_id in live:
            return False
        try:
            run_dir = self._find(run_id)
            raw = _read_json(run_dir / "manifest.json")
        except Exception:
            return False
        if str(raw.get("status") or "") not in TERMINAL_STATUSES:
            return False
        recap = raw.get("recap") or {}
        if ((recap.get("promotion") or {}).get("status")) in ("running", "pending"):
            return False
        return recap.get("status") == "written" and (run_dir / "RECAP.md").is_file()

    def recover(self, *, run_ids=None) -> list[dict]:
        """Recover interrupted manifests without replaying an uncertain side effect."""
        eligible = None if run_ids is None else frozenset(run_ids)
        reports: list[dict] = []
        if not self.root.exists():
            return reports
        try:
            live = set(self.live_run_ids())
        except Exception:
            live = None       # не знаю — прежний полный обход под замками
        for manifest_path in sorted(self.root.glob("*/*/manifest.json")):
            run_id = manifest_path.parent.name
            if eligible is not None and run_id not in eligible:
                continue
            self._paths[run_id] = manifest_path.parent
            if self.settled_without_work(run_id, live=live):
                continue
            try:
                run_dir = manifest_path.parent
                with self._locked(run_dir):
                    manifest = self._manifest_locked(run_dir)
                status = str(manifest.get("status") or "pending")
                if status == "running":
                    outstanding = self.outstanding_tools(run_id)
                    uncertain = [
                        call_id for call_id, row in outstanding.items()
                        if row.get("side_effect") is not False and row.get("idempotent") is not True
                    ]
                    with self._locked(run_dir):
                        flips = self._trailing_status_flips_locked(run_dir)
                    # Качели объявляются, только если ИМИ и решён исход. Неопределённый
                    # побочный эффект — своя причина и своя дорога (resolve_in_doubt по
                    # уликам), и подписывать её словом «качели» значит сбить того, кто
                    # потом будет разбирать: он пойдёт искать петлю вместо расписки.
                    flapping = (bool(outstanding) and not uncertain
                                and flips >= RECOVERY_FLAP_LIMIT)
                    if uncertain:
                        target = "in_doubt"
                        reason = "process restarted with an unobserved side effect"
                    elif flapping:
                        # Выход из петли. `in_doubt` выбран не за строгость, а потому что это
                        # ЕДИНСТВЕННЫЙ статус, из которого нельзя уйти обычным переходом:
                        # `transition` требует `resolve_in_doubt`. `paused` резюмер поднял бы
                        # снова, `blocked` тоже остаётся кандидатом на возобновление. И это
                        # честное имя происходящего: исход висящего вызова НЕИЗВЕСТЕН —
                        # остановить уже идущий инструмент нельзя, статус хода ему не указ.
                        target = "in_doubt"
                        reason = ("recovery and resume kept flipping this run without any "
                                  "progress; its outstanding calls need explicit reconciliation")
                    else:
                        target = "paused"
                        reason = "process restarted; no uncertain side effect observed"
                    # Машинный вид паузы едет рядом с прозой. `work_loop` — источник этих
                    # двух слов, здесь они литералами намеренно: хранилище не должно
                    # зависеть от политики. Расхождение стережёт тест (test_work_loop:
                    # словарь видов паузы совпадает с тем, что пишет хранилище).
                    details = {"outstanding_call_ids": sorted(outstanding),
                               "uncertain_call_ids": sorted(uncertain),
                               "trailing_status_flips": flips}
                    if target == "paused":
                        details["pause_kind"] = "process_recovery"
                    recovered = self.transition(
                        run_id, target, expected="running", reason=reason,
                        details=details,
                    )
                    report = {"run_id": run_id, "from": "running", "to": target,
                              "revision": recovered.get("revision")}
                    if flapping:
                        # В журнал попадает именно это слово: «качели», а не очередное
                        # рутинное «recovery». Иначе двести тридцатый оборот выглядит как первый.
                        report["flapping"] = flips
                        report["outstanding_call_ids"] = sorted(outstanding)
                    reports.append(report)
                    manifest = recovered
                recap = manifest.get("recap") or {}
                promotion = recap.get("promotion") or {}
                if promotion.get("status") == "running":
                    with self._locked(run_dir):
                        fresh = self._manifest_locked(run_dir)
                        fresh_recap = dict(fresh.get("recap") or {})
                        fresh_promotion = dict(fresh_recap.get("promotion") or {})
                        if fresh_promotion.get("status") == "running":
                            fresh_promotion["status"] = "pending"
                            fresh_promotion["recovered_at"] = _utc_now()
                            fresh_recap["promotion"] = fresh_promotion
                            fresh["recap"] = fresh_recap
                            fresh["revision"] = int(fresh.get("revision") or 0) + 1
                            fresh["updated_at"] = _utc_now()
                            self._event_locked(run_dir, fresh, "recap_promotion_recovered", {})
                            _atomic_json(manifest_path, fresh)
                            reports.append({"run_id": run_id, "recap_promotion": "pending"})
                            manifest = fresh
                if (self.promotion_hook is not None and manifest.get("status") in TERMINAL_STATUSES
                        and (manifest.get("recap") or {}).get("status") == "written"
                        and ((manifest.get("recap") or {}).get("promotion") or {}).get("status") == "pending"):
                    self.promote_recap(run_id)
            except Exception as exc:
                reports.append({"run_id": run_id, "error": f"{type(exc).__name__}: {exc}"})
        return reports

    def write_recap(self, run_id: str, recap_markdown: str, *, promote: bool = True) -> dict:
        """Write an immutable terminal recap and optionally run the promotion hook."""
        recap_text = str(recap_markdown or "").strip()
        if not recap_text:
            raise ValueError("RECAP must not be empty")
        recap_payload = (recap_text + "\n").encode("utf-8")
        digest = _sha256(recap_payload)
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            if manifest.get("status") not in TERMINAL_STATUSES:
                raise InvalidTransition(f"{run_id}: RECAP requires a terminal run")
            path = run_dir / "RECAP.md"
            if path.exists():
                current = path.read_bytes()
                if current != recap_payload:
                    raise RunConflict(f"{run_id}: RECAP already exists with different content")
                newly_written = False
            else:
                _atomic_bytes(path, recap_payload)
                newly_written = True
            recap = dict(manifest.get("recap") or {})
            if newly_written or recap.get("status") != "written":
                recap.update({
                    "status": "written", "path": "RECAP.md", "sha256": digest,
                    "size": len(recap_payload), "written_at": _utc_now(),
                })
                recap.setdefault("promotion", {
                    "status": "pending" if self.promotion_hook is not None else "not_configured",
                })
                manifest["recap"] = recap
                self._event_locked(run_dir, manifest, "recap_written", {
                    "path": "RECAP.md", "sha256": digest, "size": len(recap_payload),
                })
                manifest["revision"] = int(manifest.get("revision") or 0) + 1
                manifest["updated_at"] = _utc_now()
                _atomic_json(run_dir / "manifest.json", manifest)
        return self.promote_recap(run_id) if promote and self.promotion_hook is not None else self.manifest(run_id)

    def promote_recap(self, run_id: str) -> dict:
        """Invoke the configured idempotent promotion hook at most once per manifest."""
        if self.promotion_hook is None:
            return self.manifest(run_id)
        run_dir = self._find(run_id)
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            if manifest.get("status") not in TERMINAL_STATUSES:
                raise InvalidTransition(f"{run_id}: promotion requires a terminal run")
            recap = dict(manifest.get("recap") or {})
            if recap.get("status") != "written" or not (run_dir / "RECAP.md").is_file():
                raise RunConflict(f"{run_id}: RECAP is not written")
            promotion = dict(recap.get("promotion") or {})
            if promotion.get("status") == "done":
                return manifest
            if promotion.get("status") == "running":
                return manifest
            promotion.update({"status": "running", "attempted_at": _utc_now()})
            recap["promotion"] = promotion
            manifest["recap"] = recap
            manifest["revision"] = int(manifest.get("revision") or 0) + 1
            manifest["updated_at"] = _utc_now()
            _atomic_json(run_dir / "manifest.json", manifest)
            context = RunContext.from_dict(manifest.get("context") or {}).with_status(
                str(manifest.get("status") or "done"))
            hook_manifest = json.loads(json.dumps(manifest))
        try:
            promoted = self.promotion_hook(context, run_dir / "RECAP.md", hook_manifest)
            if isinstance(promoted, dict):
                event_id = str(promoted.get("id") or promoted.get("event_id") or "")
                hook_data = promoted
            else:
                event_id = str(promoted or "")
                hook_data = {}
        except Exception as exc:
            with self._locked(run_dir):
                manifest = self._manifest_locked(run_dir)
                recap = dict(manifest.get("recap") or {})
                promotion = dict(recap.get("promotion") or {})
                promotion.update({"status": "pending", "last_error": f"{type(exc).__name__}: {exc}"})
                recap["promotion"] = promotion
                manifest["recap"] = recap
                self._event_locked(run_dir, manifest, "recap_promotion_failed", {
                    "error": f"{type(exc).__name__}: {exc}",
                })
                manifest["revision"] = int(manifest.get("revision") or 0) + 1
                manifest["updated_at"] = _utc_now()
                _atomic_json(run_dir / "manifest.json", manifest)
            raise
        with self._locked(run_dir):
            manifest = self._manifest_locked(run_dir)
            recap = dict(manifest.get("recap") or {})
            promotion = dict(recap.get("promotion") or {})
            # A racing recovery may already have committed the same idempotent hook result.
            if promotion.get("status") != "done":
                promotion.update({"status": "done", "event_id": event_id, "promoted_at": _utc_now()})
                if hook_data:
                    promotion["receipt"] = hook_data
                recap["promotion"] = promotion
                manifest["recap"] = recap
                self._event_locked(run_dir, manifest, "run_promoted", {"event_id": event_id})
                manifest["revision"] = int(manifest.get("revision") or 0) + 1
                manifest["updated_at"] = _utc_now()
                _atomic_json(run_dir / "manifest.json", manifest)
            return manifest


def _promotion_event(kind, source):
    import forks_runtime
    import memory_life
    store = forks_runtime.active()
    if store is None:
        return next((row for row in reversed(memory_life.iter_events(kinds={kind}))
                     if str(row.get('source_id') or '') == source), None)
    with store.lock:
        store.check()
        row = store.db.execute('''SELECT id FROM promotion WHERE kind=? AND source=?
                                  ORDER BY ts DESC,id DESC LIMIT 1''', (kind,source)).fetchone()
        return memory_life.get_event(row[0]) if row else None


def life_event_promotion(context: RunContext, recap_path: Path, manifest: dict) -> str:
    """Idempotently promote a terminal run into the existing append-only life spine.

    This hook is opt-in so isolated tests or alternate server roots cannot
    accidentally write to the process-global Praxis memory tree.
    """
    import memory_life

    run_dir = recap_path.parent
    artifact_refs: list[str] = []
    events_path = run_dir / "events.jsonl"
    if events_path.exists():
        with events_path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if row.get("kind") != "artifact_created":
                    continue
                artifact = row.get("artifact") or {}
                artifact_id = str(artifact.get("artifact_id") or "")
                if not artifact_id:
                    continue
                source_id = f"{context.run_id}:{artifact_id}"
                existing = _promotion_event('artifact_receipt', source_id)
                if existing is not None:
                    artifact_refs.append(str(existing.get("id") or ""))
                    continue
                receipt = memory_life.append_event(
                    "artifact_receipt",
                    chat_id=context.delivery_chat_id or context.origin_chat_id,
                    actor="Praxis", direction="internal",
                    text=(f"Artifact {artifact_id} exists and is content-verified "
                          f"for run {context.run_id}."),
                    source="forge", source_id=source_id,
                    salience=2, refs=(),
                    dedupe_key=f"artifact_receipt:{context.run_id}:{artifact_id}",
                    meta={
                        "run_id": context.run_id,
                        "artifact_id": artifact_id,
                        "path": str(artifact.get("path") or ""),
                        "sha256": str(artifact.get("sha256") or ""),
                        "size": artifact.get("size"),
                        "name": str(artifact.get("name") or ""),
                        "media_type": str(artifact.get("media_type") or ""),
                    },
                )
                artifact_refs.append(str(receipt.get("id") or ""))

    prior = _promotion_event('run_episode', context.run_id)
    if prior:
        return str(prior['id'])
    recap_rel = str((manifest.get("recap") or {}).get("path") or recap_path.name)
    text = (f"Run {context.run_id} завершён ({manifest.get('status')}): {context.goal}; "
            f"recap={context.context_snapshot.rsplit('/', 1)[0]}/{recap_rel}")
    event = memory_life.append_event(
        "run_episode", chat_id=context.delivery_chat_id or context.origin_chat_id,
        actor="Praxis", direction="internal", text=text,
        source="run_manager", source_id=context.run_id, salience=2,
        refs=tuple(ref for ref in artifact_refs if ref), dedupe_key=f"run_episode:{context.run_id}",
        meta={
            "run_id": context.run_id, "kind": context.kind,
            "status": manifest.get("status"), "recap": recap_rel,
            "context_snapshot": context.context_snapshot,
            "forge_task_id": context.forge_task_id,
        },
    )
    return str(event.get("id") or "")
