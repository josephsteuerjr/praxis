"""Durable storage core for direct and scheduled Telegram side effects.

The module deliberately knows nothing about Telethon, asyncio, an LLM, or the
agent loop.  A caller resolves the exact Telegram destination first and then
persists an immutable send intent here *before* touching the network.  Retrying
the same caller-owned key always yields the same signed MTProto ``random_id``.

Each intent owns a small append-only JSONL journal.  File payloads are copied to
private immutable staging before the intent is fsynced.  A damaged complete
line or an unterminated crash tail is preserved in ``quarantine/`` and the last
valid state remains replayable.  Accepted and dead-letter entries are retained;
there is intentionally no implicit pruning or deletion API.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator


EVENT_SCHEMA = "praxis.telegram.outbox.event.v1"
DEFAULT_MAX_FILE_BYTES = 250 * 1024 * 1024
DEFAULT_MAX_TEXT_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_ATTEMPTS = 12
DEFAULT_BASE_BACKOFF_SECONDS = 5.0
DEFAULT_MAX_BACKOFF_SECONDS = 3600.0
STARTUP_RECOVERY_REASON = "runner stopped during a Telegram request; transport outcome is unknown"
INTERRUPTED_TRANSPORT_REASON = "Telegram transport interrupted; transport outcome is unknown"
CONTINUITY_REPORT_PURPOSE = "tool:continuity_report"
CONTINUITY_REPORT_PREFIX = "continuity-report:"
_RECOVERY_DEAD_LETTER_REASONS = {STARTUP_RECOVERY_REASON, INTERRUPTED_TRANSPORT_REASON}

_EVENT_KINDS = frozenset({
    "intent", "attempt", "retry", "released", "accepted", "dead_letter", "requeue",
})
_ENTRY_RE = re.compile(r"^outbox-[0-9a-f]{64}$")
_EVENT_ID_RE = re.compile(r"^outbox-event-[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MIME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+\-]{0,126}/"
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+\-]{0,126}$"
)
_LOCAL_LOCK = threading.RLock()


class TelegramOutboxError(RuntimeError):
    """Base class for durable Telegram outbox failures."""


class TelegramOutboxValidationError(TelegramOutboxError, ValueError):
    """A caller supplied a value that cannot be persisted safely."""


class TelegramOutboxSecurityError(TelegramOutboxError):
    """A path or filesystem object violates the outbox boundary."""


class TelegramOutboxConflict(TelegramOutboxError):
    """An idempotency key was reused for a different immutable intent."""


class TelegramOutboxIntegrityError(TelegramOutboxError):
    """A staged payload or journal could not be verified or repaired."""


class TelegramOutboxAttemptWriteError(TelegramOutboxError):
    """The attempt row may be complete although its directory durability failed."""

    def __init__(self, attempt_event_id: str):
        super().__init__("Telegram outbox attempt durability is uncertain")
        self.attempt_event_id = attempt_event_id


def _iso_utc(epoch: float) -> str:
    return (
        dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool):
        raise TelegramOutboxValidationError(f"{label} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TelegramOutboxValidationError(f"{label} must be a finite number") from exc
    if not math.isfinite(number):
        raise TelegramOutboxValidationError(f"{label} must be a finite number")
    return number


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise TelegramOutboxValidationError(f"{label} must be a positive integer")
    return value


def _positive_int_list(value: object, label: str) -> list[int]:
    if not isinstance(value, list):
        raise TelegramOutboxValidationError(f"{label} must be a list")
    return [_positive_int(mid, label) for mid in value]


def _strict_text(value: object, label: str, *, maximum: int) -> str:
    if not isinstance(value, str):
        raise TelegramOutboxValidationError(f"{label} must be text")
    if not value or len(value) > maximum:
        raise TelegramOutboxValidationError(
            f"{label} must contain 1..{maximum} characters"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise TelegramOutboxValidationError(f"{label} contains control characters")
    return value


def _optional_body_text(value: object, label: str, *, maximum: int) -> str:
    if not isinstance(value, str):
        raise TelegramOutboxValidationError(f"{label} must be text")
    if len(value) > maximum or "\x00" in value:
        raise TelegramOutboxValidationError(f"invalid {label}")
    return value


MEDIA_KINDS = ("photo", "audio", "document")
LEGACY_MEDIA_KIND = "document"


def _media_kind(value: object) -> str:
    """Тип вложения — часть НАМЕРЕНИЯ, а не решение транспорта.

    13.08.2026. До этой строки durable-путь адресной отправки знал только «файл» и
    строил `OutboundMedia(kind="document")` жёстко. Значит фото, отправленное по
    явному адресу, приезжало к человеку документом, а голосовое теряло `voice_note`
    — и никакая квитанция не могла этого показать, потому что тип нигде не хранился.
    Теперь он записан до сети и переживает падение вместе с остальным намерением.
    """
    text = str(value or "").strip().lower()
    if text not in MEDIA_KINDS:
        raise TelegramOutboxValidationError(
            f"media_kind must be one of {', '.join(MEDIA_KINDS)}")
    return text


def _file_payload_with_kind(payload: dict[str, Any]) -> dict[str, Any]:
    """Читать старую запись файла так, как она и означала: документ, не голосовое."""
    filled = dict(payload)
    filled.setdefault("media_kind", LEGACY_MEDIA_KIND)
    filled.setdefault("voice_note", False)
    return filled


def _telegram_id(value: object, label: str, *, positive: bool) -> int:
    if isinstance(value, bool):
        raise TelegramOutboxValidationError(f"{label} must be an integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        result = int(value)
        if str(result) != value:
            raise TelegramOutboxValidationError(f"{label} must be canonical decimal")
    else:
        raise TelegramOutboxValidationError(f"{label} must be an integer")
    if result < -(1 << 63) or result > (1 << 63) - 1:
        raise TelegramOutboxValidationError(f"{label} is outside signed int64")
    if positive and result <= 0:
        raise TelegramOutboxValidationError(f"{label} must be positive")
    if not positive and result == 0:
        raise TelegramOutboxValidationError(f"{label} must not be zero")
    return result


def _optional_message_id(value: object, label: str) -> int | None:
    if value is None:
        return None
    return _telegram_id(value, label, positive=True)


def _key(value: object) -> str:
    return _strict_text(value, "idempotency key", maximum=512)


def _turn_duplicate_key(run_id: object, peer_id: object, topic_id: object,
                        text: str, call_id: object = None) -> str:
    """Same-turn text dedupe: same run -> same destination -> same text.

    The primary outbox key is per call_id, so two reply calls inside one turn
    own two keys and both deliver (live case 24.09: AbstractDL #109156/#109159
    left in the same second).  This derived key is content-addressed instead:
    an identical text to the same peer/topic within the same run is the same
    speech act, whatever call id produced it.  Byte-exact by design; a
    deliberately repeated text should differ by at least a character.

    Scheduled occurrences deliberately share ``schedule:<task_id>`` across due
    times.  Their occurrence-owned call id is therefore part of the derived
    identity: a new occurrence must not replay an older accepted notice, while
    a retry of the same occurrence still returns its original primary intent.
    """
    run = _strict_text(run_id, 'run_id', maximum=256)
    if run.startswith("schedule:"):
        run = f"{run}:{_strict_text(call_id, 'call_id', maximum=256)}"
    digest = hashlib.sha256(str(text).encode("utf-8")).hexdigest()
    return ("turn-dedupe:"
            f"{run}:"
            f"{_telegram_id(peer_id, 'peer_id', positive=False)}:"
            f"{_optional_message_id(topic_id, 'topic_id')}:{digest}")


def stable_random_id(idempotency_key: str) -> int:
    """Return a deterministic, non-zero signed int64 MTProto random id."""

    key = _key(idempotency_key)
    digest = hashlib.sha256(
        b"praxis.telegram.outbox.random-id.v1\0" + key.encode("utf-8")
    ).digest()
    unsigned = int.from_bytes(digest[:8], "big", signed=False)
    signed = unsigned - (1 << 64) if unsigned >= (1 << 63) else unsigned
    return signed or 1


def _entry_id(key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"outbox-{digest}"


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(path), flags)
    try:
        # An attempt row is not proven durable until its directory entry is too.
        # In particular begin_attempt relies on this error becoming an uncertain
        # attempt write, never a licence to issue a network request.
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short Telegram outbox write")
        view = view[written:]


def _mkdir_durable(path: Path, *, full_chain: bool = False) -> None:
    """Create directories and persist new names; root retries confirm all ancestors."""
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    path.mkdir(parents=True, exist_ok=True)
    if full_chain:
        # A previous attempt may have created the directories and then failed an
        # ancestor fsync. Confirm the whole chain on every root opening, not only
        # when this particular attempt happened to create the names.
        cursor = path.parent
        while True:
            _fsync_directory(cursor)
            if cursor.parent == cursor:
                break
            cursor = cursor.parent
    else:
        for created in reversed(missing):
            _fsync_directory(created.parent)


def _atomic_bytes(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(temp), flags, mode)
    try:
        _write_all(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        try:
            os.chmod(temp, mode)
        except OSError:
            pass
        os.replace(temp, path)
        _fsync_directory(path.parent)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


class _InterProcessLock:
    """Advisory OS lock; process death releases it without PID probing."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path = path
        self.timeout = max(0.1, float(timeout))
        self.fd: int | None = None

    def __enter__(self) -> "_InterProcessLock":
        if self.path.is_symlink():
            raise TelegramOutboxSecurityError("outbox lock must not be a symlink")
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        self.fd = os.open(str(self.path), flags, 0o600)
        if os.fstat(self.fd).st_size == 0:
            os.write(self.fd, b"0")
            os.fsync(self.fd)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._try_lock()
                return self
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    self.fd = None
                    raise TimeoutError("Telegram outbox is busy")
                time.sleep(0.02)

    def _try_lock(self) -> None:
        assert self.fd is not None
        if os.name == "nt":
            import msvcrt

            os.lseek(self.fd, 0, os.SEEK_SET)
            msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None


def _unique_json(payload: bytes) -> dict[str, Any]:
    def unique(pairs):
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    value = json.loads(payload.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("event must be an object")
    return value


class TelegramOutbox:
    """Crash-safe intent/receipt store for exact Telegram sends."""

    def __init__(
        self,
        root: str | os.PathLike[str] | None = None,
        *,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES,
        max_attempts: int | None = DEFAULT_MAX_ATTEMPTS,
        base_backoff_seconds: float = DEFAULT_BASE_BACKOFF_SECONDS,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
        clock: Callable[[], float] = time.time,
        lock_timeout: float = 10.0,
    ) -> None:
        if root is None:
            base = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
            root = base / "memory" / ".state" / "telegram_outbox"
        raw_root = Path(root).expanduser()
        if raw_root.exists() and raw_root.is_symlink():
            raise TelegramOutboxSecurityError("outbox root must not be a symlink")
        _mkdir_durable(raw_root, full_chain=True)
        self.root = raw_root.resolve()
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        self.entries_dir = self._directory("entries")
        self.files_dir = self._directory("files")
        self.quarantine_dir = self._directory("quarantine")
        self.settlements_dir = self._directory("settlements")
        self.lock_path = self.root / ".lock"
        # 25.09: кэш состояний по подписи файла (mtime_ns, size, ino). Тик outbox каждые
        # 15 с звал pending()/accepted() — и те читали и разбирали ВСЕ 3934 журнала
        # (18 МБ) заново: py-spy на проде показал в этом 60–90 % ЦП раннера. Журнал
        # append-only, любое изменение меняет подпись; нетронутый файл читать незачем.
        self._state_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any] | None]] = {}
        self.max_file_bytes = _positive_int(max_file_bytes, "max_file_bytes")
        self.max_text_bytes = _positive_int(max_text_bytes, "max_text_bytes")
        if max_attempts is not None:
            max_attempts = _positive_int(max_attempts, "max_attempts")
        self.max_attempts = max_attempts
        self.base_backoff_seconds = _finite_number(
            base_backoff_seconds, "base_backoff_seconds"
        )
        self.max_backoff_seconds = _finite_number(
            max_backoff_seconds, "max_backoff_seconds"
        )
        if self.base_backoff_seconds <= 0 or self.max_backoff_seconds <= 0:
            raise TelegramOutboxValidationError("backoff values must be positive")
        if self.max_backoff_seconds < self.base_backoff_seconds:
            raise TelegramOutboxValidationError(
                "max_backoff_seconds must be >= base_backoff_seconds"
            )
        self.clock = clock
        self.lock_timeout = max(0.1, _finite_number(lock_timeout, "lock_timeout"))
        # Only exact attempts that failed structural recovery, never attempts
        # opened by a live transport after this store has started.
        self._held_recovery_attempts: dict[str, str] = {}
        self._unsettled_dead_letters: dict[str, str] = {}
        self._unreadable_at_recovery: set[Path] = set()
        self._startup_report_attempts: dict[str, dict[str, Any]] = {}
        self._recover(opening=True)

    def _directory(self, name: str) -> Path:
        path = self.root / name
        if path.exists() and path.is_symlink():
            raise TelegramOutboxSecurityError(f"outbox {name} must not be a symlink")
        _mkdir_durable(path)
        _fsync_directory(self.root)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return path.resolve()

    @contextlib.contextmanager
    def _guard(self) -> Iterator[None]:
        with _LOCAL_LOCK, _InterProcessLock(self.lock_path, self.lock_timeout):
            yield

    def _event_path(self, entry_id: str) -> Path:
        if not _ENTRY_RE.fullmatch(entry_id):
            raise TelegramOutboxValidationError("invalid outbox entry id")
        return self.entries_dir / f"{entry_id}.jsonl"

    def _blob_path(self, entry_id: str) -> Path:
        if not _ENTRY_RE.fullmatch(entry_id):
            raise TelegramOutboxValidationError("invalid outbox entry id")
        return self.files_dir / f"{entry_id}.blob"

    def _new_event(self, entry_id: str, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        now = _finite_number(self.clock(), "clock result")
        return {
            "schema": EVENT_SCHEMA,
            "event_id": f"outbox-event-{uuid.uuid4().hex}",
            "entry_id": entry_id,
            "at": _iso_utc(now),
            "at_epoch": now,
            "kind": kind,
            "data": data,
        }

    @staticmethod
    def _validate_event(row: dict[str, Any], expected_entry_id: str) -> None:
        if set(row) != {
            "schema", "event_id", "entry_id", "at", "at_epoch", "kind", "data"
        }:
            raise ValueError("event has unexpected fields")
        if row.get("schema") != EVENT_SCHEMA:
            raise ValueError("invalid event schema")
        if not isinstance(row.get("event_id"), str) or not _EVENT_ID_RE.fullmatch(
            row["event_id"]
        ):
            raise ValueError("invalid event id")
        if row.get("entry_id") != expected_entry_id:
            raise ValueError("entry id/path mismatch")
        if row.get("kind") not in _EVENT_KINDS or not isinstance(row.get("data"), dict):
            raise ValueError("invalid event kind/data")
        if not isinstance(row.get("at"), str) or not row["at"].endswith("Z"):
            raise ValueError("invalid event timestamp")
        dt.datetime.fromisoformat(row["at"][:-1] + "+00:00")
        _finite_number(row.get("at_epoch"), "event timestamp")

    def _append_event_locked(self, path: Path, row: dict[str, Any]) -> None:
        payload = (
            json.dumps(
                row, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(path), flags, 0o600)
        try:
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_directory(path.parent)

    def _quarantine_bytes_locked(self, source: str, payload: bytes, reason: str) -> None:
        token = f"{int(self.clock() * 1000):013d}-{uuid.uuid4().hex}"
        raw_path = self.quarantine_dir / f"{token}.bin"
        meta_path = self.quarantine_dir / f"{token}.json"
        _atomic_bytes(raw_path, payload)
        metadata = {
            "schema": "praxis.telegram.outbox.quarantine.v1",
            "at": _iso_utc(float(self.clock())),
            "source": str(source)[:300],
            "reason": str(reason)[:1000],
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "artifact": raw_path.name,
        }
        _atomic_bytes(
            meta_path,
            (json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
        )

    def _quarantine_path_locked(self, path: Path, reason: str) -> None:
        token = f"{int(self.clock() * 1000):013d}-{uuid.uuid4().hex}"
        target = self.quarantine_dir / f"{token}.artifact"
        os.replace(path, target)
        _fsync_directory(path.parent)
        _fsync_directory(self.quarantine_dir)
        metadata = {
            "schema": "praxis.telegram.outbox.quarantine.v1",
            "at": _iso_utc(float(self.clock())),
            "source": path.name,
            "reason": str(reason)[:1000],
            "artifact": target.name,
        }
        _atomic_bytes(
            self.quarantine_dir / f"{token}.json",
            (json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
        )

    def _intent_state(self, row: dict[str, Any]) -> dict[str, Any]:
        data = row["data"]
        if set(data) != {"key", "kind", "intent", "delivery", "payload", "random_id"}:
            raise ValueError("invalid intent fields")
        key = _key(data.get("key"))
        entry_id = _entry_id(key)
        if entry_id != row["entry_id"]:
            raise ValueError("idempotency key hash mismatch")
        kind = data.get("kind")
        if kind not in {"text", "file"}:
            raise ValueError("invalid payload kind")
        intent = data.get("intent")
        if (not isinstance(intent, dict)
                or not {"run_id", "call_id", "purpose"} <= set(intent)
                or set(intent) - {"run_id", "call_id", "purpose",
                                   "addressed_observed_message_id", "addressed_observed_message_ids"}):
            raise ValueError("invalid intent metadata")
        run_id = _strict_text(intent.get("run_id"), "run_id", maximum=256)
        call_id = _strict_text(intent.get("call_id"), "call_id", maximum=256)
        purpose = _strict_text(intent.get("purpose"), "purpose", maximum=256)
        delivery = data.get("delivery")
        if not isinstance(delivery, dict) or set(delivery) != {
            "peer_id", "topic_id", "reply_to"
        }:
            raise ValueError("invalid delivery fields")
        peer_id = _telegram_id(delivery.get("peer_id"), "peer_id", positive=False)
        topic_id = _optional_message_id(delivery.get("topic_id"), "topic_id")
        reply_to = _optional_message_id(delivery.get("reply_to"), "reply_to")
        expected_random_id = stable_random_id(key)
        if data.get("random_id") != expected_random_id:
            raise ValueError("random id/key mismatch")
        payload = data.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("invalid payload")
        if kind == "text":
            if set(payload) != {"text"}:
                raise ValueError("invalid text payload")
            text = _optional_body_text(payload.get("text"), "text", maximum=self.max_text_bytes)
            if not text or len(text.encode("utf-8")) > self.max_text_bytes:
                raise ValueError("text is empty or exceeds configured byte limit")
            canonical_payload = {"text": text}
        else:
            # `media_kind`/`voice_note` появились 13.08.2026. Записи старше их не несут,
            # и это не порча: тогда адресный путь умел ровно документ. Читаем такие
            # записи умолчанием, новые — требуем полными.
            if set(payload) not in (
                {"staged_relpath", "visible_filename", "mime", "sha256", "size", "caption"},
                {"staged_relpath", "visible_filename", "mime", "sha256", "size", "caption",
                 "media_kind", "voice_note"},
            ):
                raise ValueError("invalid file payload")
            expected_relpath = f"files/{row['entry_id']}.blob"
            if payload.get("staged_relpath") != expected_relpath:
                raise ValueError("staged path/entry mismatch")
            visible = self._visible_filename(payload.get("visible_filename"))
            mime = self._mime(payload.get("mime"))
            sha256 = payload.get("sha256")
            if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
                raise ValueError("invalid staged SHA-256")
            size = _positive_int(payload.get("size"), "staged size")
            if size > self.max_file_bytes:
                raise ValueError("staged file exceeds configured byte limit")
            caption = _optional_body_text(payload.get("caption"), "caption", maximum=4096)
            canonical_payload = {
                "staged_relpath": expected_relpath,
                "visible_filename": visible,
                "mime": mime,
                "sha256": sha256,
                "size": size,
                "caption": caption,
                "media_kind": _media_kind(payload.get("media_kind", LEGACY_MEDIA_KIND)),
                "voice_note": bool(payload.get("voice_note", False)),
            }
        return {
            "id": row["entry_id"],
            "key": key,
            "kind": kind,
            "state": "pending",
            "run_id": run_id,
            "call_id": call_id,
            "purpose": purpose,
            **({"addressed_observed_message_id": _positive_int(
                intent["addressed_observed_message_id"], "addressed_observed_message_id")}
               if "addressed_observed_message_id" in intent else {}),
            **({"addressed_observed_message_ids": _positive_int_list(
                intent["addressed_observed_message_ids"], "addressed_observed_message_ids")}
               if "addressed_observed_message_ids" in intent else {}),
            "peer_id": peer_id,
            "topic_id": topic_id,
            "reply_to": reply_to,
            "random_id": expected_random_id,
            "payload": canonical_payload,
            "attempts": 0,
            "next_attempt_at": float(row["at_epoch"]),
            # Eligible as soon as the intent is durable. Failed attempts still
            # respect next_attempt_at, including after journal recovery.
            "not_before": float(row["at_epoch"]) if kind == "file" else 0.0,
            "last_error": "",
            "receipt": None,
            "created_at": row["at"],
            "updated_at": row["at"],
        }

    def _apply_event(
        self, state: dict[str, Any] | None, row: dict[str, Any]
    ) -> dict[str, Any]:
        kind = row["kind"]
        data = row["data"]
        if state is None:
            if kind != "intent":
                raise ValueError("journal does not begin with intent")
            return self._intent_state(row)
        result = dict(state)
        if kind == "intent":
            raise ValueError("duplicate intent")
        if kind == "attempt":
            if state["state"] not in {"pending", "retry"}:
                raise ValueError("attempt after terminal or active state")
            if set(data) != {"attempt"}:
                raise ValueError("invalid attempt fields")
            attempt = _positive_int(data.get("attempt"), "attempt")
            if attempt != state["attempts"] + 1:
                raise ValueError("non-sequential attempt")
            result["state"] = "in_flight"
            result["attempt_event_id"] = row["event_id"]
        elif kind == "accepted":
            # ⚠ У файла расписка шире: она обязана называть АДРЕС и ВИД вложения, иначе
            # «что-то ушло» неотличимо от «ушла картинка кому надо» — 13.08.2026 именно
            # на этой неразличимости она отчиталась о неотправленном фото. Поля доказа-
            # тельства не принимаются на веру из журнала: они пересобираются из самого
            # намерения, и запись, спорящая со своим намерением, — порча, а не расписка.
            proof = self._file_receipt_proof(state)
            # Расписка, выписанная до 13.08, короче — но это та же отправка. Журнал с
            # такой записью обязан читаться: иначе «мы расширили расписку» означало бы
            # «уже доставленные файлы стали нечитаемы», а это потеря, а не строгость.
            if set(data) == {"message_id", "random_id"}:
                proof = {}
            elif set(data) != {"message_id", "random_id"} | set(proof):
                raise ValueError("invalid acceptance receipt")
            message_id = _telegram_id(data.get("message_id"), "message_id", positive=True)
            random_id = _telegram_id(data.get("random_id"), "random_id", positive=False)
            if random_id != state["random_id"]:
                raise ValueError("acceptance random id mismatch")
            if any(data.get(name) != value for name, value in proof.items()):
                raise ValueError("acceptance receipt disagrees with its intent")
            receipt = {"message_id": message_id, "random_id": random_id, **proof}
            if state["state"] == "accepted":
                if state["receipt"] != receipt:
                    raise ValueError("conflicting acceptance receipt")
                return state
            result["state"] = "accepted"
            result["receipt"] = receipt
            result["next_attempt_at"] = None
            result["last_error"] = ""
        elif kind == "released":
            # A final-door hold happened before the mutating RPC. Release that exact
            # attempt without charging the failure budget or risking a dead-letter.
            if state["state"] != "in_flight":
                raise ValueError("attempt release outside in_flight state")
            if set(data) != {"reason", "next_attempt_at"}:
                raise ValueError("invalid release fields")
            reason = _optional_body_text(data.get("reason"), "release reason", maximum=4000)
            next_at = _finite_number(data.get("next_attempt_at"), "next attempt")
            result["state"] = "pending"
            result["last_error"] = reason
            result["next_attempt_at"] = next_at
        elif kind == "retry":
            if state["state"] not in {"pending", "retry", "in_flight"}:
                raise ValueError("retry after terminal state")
            if set(data) != {"attempt", "error", "delay_seconds", "next_attempt_at"}:
                raise ValueError("invalid retry fields")
            attempt = _positive_int(data.get("attempt"), "attempt")
            if attempt != state["attempts"] + 1:
                raise ValueError("non-sequential retry attempt")
            error = _optional_body_text(data.get("error"), "error", maximum=4000)
            delay = _finite_number(data.get("delay_seconds"), "retry delay")
            next_at = _finite_number(data.get("next_attempt_at"), "next attempt")
            if delay < 0 or delay > self.max_backoff_seconds:
                raise ValueError("retry delay outside configured bound")
            result["state"] = "retry"
            result["attempts"] = attempt
            result["last_error"] = error
            result["next_attempt_at"] = next_at
        elif kind == "dead_letter":
            if state["state"] == "accepted":
                raise ValueError("dead-letter after acceptance")
            if set(data) != {"reason", "attempts", "automatic"}:
                raise ValueError("invalid dead-letter fields")
            reason = _optional_body_text(
                data.get("reason"), "dead-letter reason", maximum=4000
            )
            if not reason:
                raise ValueError("dead-letter reason must not be empty")
            attempts = data.get("attempts")
            if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
                raise ValueError("invalid dead-letter attempt count")
            if attempts < state["attempts"] or not isinstance(data.get("automatic"), bool):
                raise ValueError("invalid dead-letter transition")
            result["state"] = "dead_letter"
            result["attempts"] = attempts
            result["last_error"] = reason
            result["next_attempt_at"] = None
            result["dead_letter_event_id"] = row["event_id"]
        elif kind == "requeue":
            if state["state"] != "dead_letter":
                raise ValueError("only a dead-letter can be requeued")
            if set(data) != {"reason"}:
                raise ValueError("invalid requeue fields")
            _strict_text(data.get("reason"), "requeue reason", maximum=1000)
            result["state"] = "pending"
            result["attempts"] = 0
            result["last_error"] = ""
            result["next_attempt_at"] = float(row["at_epoch"])
            result.pop("dead_letter_event_id", None)
        result["updated_at"] = row["at"]
        return result

    def _load_state_locked(self, path: Path) -> dict[str, Any] | None:
        try:
            return self._read_repair_journal_locked(path)
        except OSError as exc:
            # A journal is unavailable until both the damage evidence and the
            # repaired prefix are durable. Do not expose that prefix as state on
            # repair failure; the scanner can isolate this one journal instead.
            raise TelegramOutboxIntegrityError(f"cannot read or repair outbox journal: {exc}") from exc

    def _repair_guard_path(self, path: Path) -> Path:
        return self.quarantine_dir / f".{path.name}.repair"

    def _read_repair_guard_locked(self, path: Path, guard: Path) -> dict[str, Any]:
        try:
            row = _unique_json(guard.read_bytes())
        except (ValueError, TypeError, UnicodeError) as exc:
            raise TelegramOutboxIntegrityError("invalid outbox repair guard") from exc
        fields = {"schema", "entry_id", "original_sha256", "repaired_sha256"}
        entry_id = path.name[:-6]
        if (set(row) != fields
                or row.get("schema") != "praxis.telegram.outbox.repair.v1"
                or row.get("entry_id") != entry_id
                or not isinstance(row.get("original_sha256"), str)
                or not _SHA256_RE.fullmatch(row["original_sha256"])
                or not isinstance(row.get("repaired_sha256"), str)
                or not _SHA256_RE.fullmatch(row["repaired_sha256"])
                or row["original_sha256"] == row["repaired_sha256"]):
            raise TelegramOutboxIntegrityError("invalid outbox repair guard")
        return row

    @staticmethod
    def _confirm_repaired_journal_locked(path: Path, guard: Path) -> None:
        # A post-replace directory error leaves the repaired bytes visible, but their
        # name is not known durable. Keep the guard until both file data and the entries
        # directory are confirmed; failed confirmation must not expose any state.
        flags = os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(path), flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_directory(path.parent)
        guard.unlink()
        _fsync_directory(guard.parent)

    def _read_repair_journal_locked(self, path: Path) -> dict[str, Any] | None:
        if path.is_symlink():
            self._quarantine_path_locked(path, "journal is a symlink")
            return None
        entry_id = path.name[:-6] if path.name.endswith(".jsonl") else ""
        if not _ENTRY_RE.fullmatch(entry_id) or path.parent.resolve() != self.entries_dir:
            self._quarantine_path_locked(path, "invalid journal path")
            return None
        original = path.read_bytes()
        guard = self._repair_guard_path(path)
        if guard.is_symlink():
            raise TelegramOutboxIntegrityError("outbox repair guard is a symlink")
        if guard.exists():
            repair = self._read_repair_guard_locked(path, guard)
            digest = hashlib.sha256(original).hexdigest()
            if digest == repair["repaired_sha256"]:
                self._confirm_repaired_journal_locked(path, guard)
            elif digest != repair["original_sha256"]:
                # Neither the damaged source nor the exact prefix whose repair was in
                # progress. Never reconcile, roll back, or release unknown bytes.
                raise TelegramOutboxIntegrityError("journal changed during uncertain repair")
        raw = original
        dirty = False
        if raw and not raw.endswith(b"\n"):
            boundary = raw.rfind(b"\n") + 1
            self._quarantine_bytes_locked(path.name, raw[boundary:], "unterminated crash tail")
            raw = raw[:boundary]
            dirty = True
        good: list[bytes] = []
        state: dict[str, Any] | None = None
        seen: set[str] = set()
        for line in raw.splitlines(keepends=True):
            try:
                row = _unique_json(line)
                self._validate_event(row, entry_id)
                if row["event_id"] in seen:
                    raise ValueError("duplicate event id")
                candidate = self._apply_event(state, row)
            except (ValueError, TypeError, UnicodeError) as exc:
                self._quarantine_bytes_locked(path.name, line, f"invalid event: {exc}")
                dirty = True
                continue
            state = candidate
            seen.add(row["event_id"])
            good.append(line)
        if dirty:
            if good:
                repaired = b"".join(good)
                metadata = {
                    "schema": "praxis.telegram.outbox.repair.v1",
                    "entry_id": entry_id,
                    "original_sha256": hashlib.sha256(original).hexdigest(),
                    "repaired_sha256": hashlib.sha256(repaired).hexdigest(),
                }
                # Persist the uncertainty before replacing the source. If replacement
                # succeeds but its directory fsync fails, every later reader still has
                # a durable reason to hold the otherwise valid-looking prefix.
                _atomic_bytes(
                    guard,
                    (json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n").encode(
                        "utf-8"
                    ),
                )
                _atomic_bytes(path, repaired)
                guard.unlink(missing_ok=True)
                _fsync_directory(guard.parent)
            else:
                path.unlink(missing_ok=True)
                _fsync_directory(path.parent)
        return state

    def _state_for_key_locked(self, key: str) -> dict[str, Any] | None:
        path = self._event_path(_entry_id(key))
        if not path.exists():
            return None
        return self._load_state_locked(path)

    # ---- same-turn text dedupe (24.09: AbstractDL double reply) ----------------
    # Derived keys do not own their own event files: a sidecar directory maps
    # turn-dedupe keys to the entry id of the FIRST intent that claimed them.
    # Sidecar is advisory disk state: missing/corrupt rows only cost a lost
    # dedupe, never a lost message (the primary per-call key still governs).

    def _turn_key_path(self, turn_key: str) -> Path:
        digest = hashlib.sha256(turn_key.encode("utf-8")).hexdigest()
        return self.root / "turn_dedupe" / f"{digest}.json"

    def _remember_turn_key_locked(self, turn_key: str, entry_id: str) -> None:
        try:
            path = self._turn_key_path(turn_key)
            _mkdir_durable(path.parent)
            _atomic_bytes(path, json.dumps(
                {"turn_key": turn_key, "entry_id": entry_id,
                 "at": _iso_utc(self.clock())},
                ensure_ascii=False).encode("utf-8"))
        except OSError:
            # Dedupe is best-effort by design (see comment above).
            pass

    def _turn_entry_id(self, turn_key: str) -> str | None:
        try:
            row = json.loads(
                self._turn_key_path(turn_key).read_text(encoding="utf-8"))
            value = row.get("entry_id")
            # The sidecar is only a cache. A syntactically invalid target can never
            # become a journal path or block an otherwise valid independent send.
            if row.get("turn_key") == turn_key and isinstance(value, str) and _ENTRY_RE.fullmatch(value):
                return value
            return None
        except Exception:
            return None

    @staticmethod
    def _visible_filename(value: object) -> str:
        if not isinstance(value, str) or not value or len(value) > 240:
            raise TelegramOutboxValidationError("invalid visible filename")
        if value in {".", ".."} or any(
            char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in value
        ):
            raise TelegramOutboxValidationError("visible filename must be one basename")
        return value

    @staticmethod
    def _mime(value: object) -> str:
        if not isinstance(value, str) or not _MIME_RE.fullmatch(value):
            raise TelegramOutboxValidationError("invalid MIME type")
        return value.lower()

    def _base_intent(
        self,
        *,
        key: str,
        kind: str,
        peer_id: object,
        topic_id: object,
        reply_to: object,
        run_id: object,
        call_id: object,
        purpose: object,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "key": key,
            "kind": kind,
            "intent": {
                "run_id": _strict_text(run_id, "run_id", maximum=256),
                "call_id": _strict_text(call_id, "call_id", maximum=256),
                "purpose": _strict_text(purpose, "purpose", maximum=256),
            },
            "delivery": {
                "peer_id": _telegram_id(peer_id, "peer_id", positive=False),
                "topic_id": _optional_message_id(topic_id, "topic_id"),
                "reply_to": _optional_message_id(reply_to, "reply_to"),
            },
            "payload": payload,
            "random_id": stable_random_id(key),
        }

    @staticmethod
    def _file_receipt_proof(state: dict[str, Any]) -> dict[str, Any]:
        """Что расписка о файле обязана доказывать сверх «что-то ушло».

        13.08.2026. Пробел здесь дал «пересылка успешно ушла Насте, message_id=2049» о
        картинке, которой в том сообщении не было: id принадлежал тексту, а расписка не
        различала ни адресата, ни вида вложения. Поля берутся из НЕИЗМЕНЯЕМОГО намерения
        — расписка не может согласиться с отправкой, которой не заказывали.

        Одно место на два входа (`mark_accepted` и разбор журнала): разъехавшись, они
        дали бы запись, которая читается, но не выписывается — или наоборот.
        """
        if state["kind"] != "file":
            return {}
        payload = _file_payload_with_kind(state["payload"])
        return {
            "peer_id": state["peer_id"],
            "topic_id": state["topic_id"],
            "media_kind": payload["media_kind"],
            "voice_note": bool(payload["voice_note"]),
            "sha256": payload["sha256"],
        }

    @staticmethod
    def _immutable_view(state: dict[str, Any]) -> dict[str, Any]:
        return {
            "key": state["key"],
            "kind": state["kind"],
            "intent": {
                "run_id": state["run_id"], "call_id": state["call_id"],
                "purpose": state["purpose"],
                **({"addressed_observed_message_id": state["addressed_observed_message_id"]}
                   if "addressed_observed_message_id" in state else {}),
                **({"addressed_observed_message_ids": list(state["addressed_observed_message_ids"])}
                   if "addressed_observed_message_ids" in state else {}),
            },
            "delivery": {
                "peer_id": state["peer_id"], "topic_id": state["topic_id"],
                "reply_to": state["reply_to"],
            },
            "payload": dict(state["payload"]),
            "random_id": state["random_id"],
        }

    def _public(self, state: dict[str, Any], *, verify_file: bool = False) -> dict[str, Any]:
        result = json.loads(json.dumps(state, ensure_ascii=False))
        terminal_id = result.pop("dead_letter_event_id", None)
        if terminal_id and self._unsettled_dead_letters.get(result["key"]) == terminal_id:
            result["pending_settlement_id"] = terminal_id
        if result["kind"] == "file":
            path = self._blob_path(result["id"])
            result["payload"]["staged_path"] = str(path)
            if verify_file:
                self._verify_staged_state(result)
        return result

    @staticmethod
    def _turn_intent_identity(data: dict[str, Any]) -> tuple:
        # Different calls in one turn may own the same speech act. Ignore only
        # their call-owned identifiers (key, random_id, and usually call_id).
        # Scheduled calls identify distinct occurrences and never share a send.
        intent = dict(data["intent"])
        if not intent["run_id"].startswith("schedule:"):
            intent.pop("call_id")
            # A duplicate of the same speech preserves the first call's
            # immutable view of which addressed messages it had observed.
            intent.pop("addressed_observed_message_id", None)
            intent.pop("addressed_observed_message_ids", None)
        return data["kind"], intent, data["delivery"], data["payload"]

    def prepare_text(
        self,
        idempotency_key: str,
        *,
        peer_id: int | str,
        text: str,
        run_id: str,
        call_id: str,
        purpose: str,
        topic_id: int | str | None = None,
        reply_to: int | str | None = None,
        addressed_observed_message_id: int | None = None,
        addressed_observed_message_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        key = _key(idempotency_key)
        body = _optional_body_text(text, "text", maximum=self.max_text_bytes)
        if not body or len(body.encode("utf-8")) > self.max_text_bytes:
            raise TelegramOutboxValidationError("text is empty or exceeds max_text_bytes")
        data = self._base_intent(
            key=key, kind="text", peer_id=peer_id, topic_id=topic_id,
            reply_to=reply_to, run_id=run_id, call_id=call_id, purpose=purpose,
            payload={"text": body},
        )
        # Freeze model-visible coverage in the intent, never at acceptance/replay.
        if addressed_observed_message_id is not None:
            data["intent"]["addressed_observed_message_id"] = _positive_int(
                addressed_observed_message_id, "addressed_observed_message_id")
        if addressed_observed_message_ids is not None:
            data["intent"]["addressed_observed_message_ids"] = _positive_int_list(
                addressed_observed_message_ids, "addressed_observed_message_ids")
        turn_key = _turn_duplicate_key(run_id, peer_id, topic_id, body, call_id=call_id)
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is not None:
                if self._immutable_view(state) != data:
                    raise TelegramOutboxConflict("idempotency key already owns another intent")
                return self._public(state)
            # 24.09 (AbstractDL #109156/#109159): the same run sending the SAME
            # text to the SAME peer/topic twice is one speech act duplicated by
            # a retry loop, not two intents.  Return the first entry untouched;
            # the caller's receipt stays honest (same message id, same state).
            twin_id = self._turn_entry_id(turn_key)
            if twin_id is not None:
                try:
                    twin = self._load_state_locked(self._event_path(twin_id))
                except TelegramOutboxIntegrityError as exc:
                    # A valid sidecar can outlive its journal after external cleanup.
                    # It is advisory: a missing target is a dedupe miss, not a permanent
                    # send blocker. Other journal damage remains fail-closed against a
                    # possible duplicate network send.
                    if (not isinstance(exc.__cause__, FileNotFoundError)
                            or self._event_path(twin_id).exists()):
                        raise
                    twin = None
                if (twin is not None and twin["state"] in {"pending", "retry", "accepted"}
                        and self._turn_intent_identity(self._immutable_view(twin))
                        == self._turn_intent_identity(data)):
                    return self._public(twin)
            entry_id = _entry_id(key)
            row = self._new_event(entry_id, "intent", data)
            self._append_event_locked(self._event_path(entry_id), row)
            state = self._apply_event(None, row)
            self._remember_turn_key_locked(turn_key, entry_id)
            return self._public(state)

    def _source_info(self, source: str | os.PathLike[str], destination: Path | None) -> tuple[str, int]:
        raw = Path(source).expanduser()
        if raw.is_symlink():
            raise TelegramOutboxSecurityError("source file must not be a symlink")
        try:
            resolved = raw.resolve(strict=True)
        except OSError as exc:
            raise TelegramOutboxValidationError(f"source file is unavailable: {exc}") from exc
        try:
            resolved.relative_to(self.root)
        except ValueError:
            pass
        else:
            raise TelegramOutboxSecurityError("source file must be outside the outbox")
        flags = os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            source_fd = os.open(str(resolved), flags)
        except OSError as exc:
            raise TelegramOutboxValidationError(f"cannot open source file: {exc}") from exc
        destination_fd: int | None = None
        try:
            before = os.fstat(source_fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
                raise TelegramOutboxValidationError("source must be a non-empty regular file")
            if before.st_size > self.max_file_bytes:
                raise TelegramOutboxValidationError("source exceeds max_file_bytes")
            if destination is not None:
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
                if hasattr(os, "O_BINARY"):
                    flags |= os.O_BINARY
                destination_fd = os.open(str(destination), flags, 0o600)
            digest = hashlib.sha256()
            copied = 0
            while True:
                chunk = os.read(source_fd, 1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > self.max_file_bytes:
                    raise TelegramOutboxValidationError("source exceeds max_file_bytes")
                digest.update(chunk)
                if destination_fd is not None:
                    _write_all(destination_fd, chunk)
            after = os.fstat(source_fd)
            stable_fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
            if any(getattr(before, field, None) != getattr(after, field, None)
                   for field in stable_fields) or copied != before.st_size:
                raise TelegramOutboxIntegrityError("source changed while being staged")
            if destination_fd is not None:
                os.fsync(destination_fd)
            return digest.hexdigest(), copied
        finally:
            if destination_fd is not None:
                os.close(destination_fd)
            os.close(source_fd)

    def prepare_file(
        self,
        idempotency_key: str,
        *,
        peer_id: int | str,
        source: str | os.PathLike[str],
        visible_filename: str | None,
        mime: str,
        caption: str,
        run_id: str,
        call_id: str,
        purpose: str,
        topic_id: int | str | None = None,
        reply_to: int | str | None = None,
        media_kind: str = "document",
        voice_note: bool = False,
    ) -> dict[str, Any]:
        key = _key(idempotency_key)
        entry_id = _entry_id(key)
        raw_source = Path(source).expanduser()
        filename = self._visible_filename(visible_filename or raw_source.name)
        mime_value = self._mime(mime)
        caption_value = _optional_body_text(caption, "caption", maximum=4096)
        kind_value = _media_kind(media_kind)
        voice_value = bool(voice_note) and kind_value == "audio"
        common = self._base_intent(
            key=key, kind="file", peer_id=peer_id, topic_id=topic_id,
            reply_to=reply_to, run_id=run_id, call_id=call_id, purpose=purpose,
            payload={},
        )
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is not None:
                if state["kind"] != "file":
                    raise TelegramOutboxConflict("idempotency key already owns another intent")
                sha256, size = self._source_info(source, None)
                expected_payload = {
                    "staged_relpath": f"files/{entry_id}.blob",
                    "visible_filename": filename,
                    "mime": mime_value,
                    "sha256": sha256,
                    "size": size,
                    "caption": caption_value,
                    "media_kind": kind_value,
                    "voice_note": voice_value,
                }
                common["payload"] = expected_payload
                stored = self._immutable_view(state)
                # Записи, сделанные до того, как тип вложения стал частью намерения,
                # означали ровно «документ»: тогда другого пути не было. Дочитываем их
                # умолчанием, а не объявляем конфликтом — иначе повтор уже стоящей в
                # очереди отправки упал бы на нашей же новой строчке.
                stored["payload"] = _file_payload_with_kind(stored["payload"])
                if stored != common:
                    raise TelegramOutboxConflict("idempotency key already owns another intent")
                return self._public(state, verify_file=True)
            blob = self._blob_path(entry_id)
            temp = blob.with_name(f".{blob.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            try:
                sha256, size = self._source_info(source, temp)
                if blob.exists() or blob.is_symlink():
                    self._quarantine_path_locked(blob, "orphan staged file replaced by new intent")
                os.replace(temp, blob)
                _fsync_directory(self.files_dir)
            finally:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
            common["payload"] = {
                "staged_relpath": f"files/{entry_id}.blob",
                "visible_filename": filename,
                "mime": mime_value,
                "sha256": sha256,
                "size": size,
                "caption": caption_value,
                "media_kind": kind_value,
                "voice_note": voice_value,
            }
            row = self._new_event(entry_id, "intent", common)
            self._append_event_locked(self._event_path(entry_id), row)
            state = self._apply_event(None, row)
            return self._public(state, verify_file=True)

    def _verify_staged_state(self, state: dict[str, Any]) -> None:
        if state["kind"] != "file":
            return
        path = self._blob_path(state["id"])
        payload = state["payload"]
        try:
            if path.is_symlink() or not path.is_file():
                raise TelegramOutboxIntegrityError(f"staged file is missing: {state['id']}")
            size = path.stat().st_size
            digest = _sha256_path(path)
        except OSError as exc:
            raise TelegramOutboxIntegrityError(f"cannot read staged file: {exc}") from exc
        if size != payload["size"] or digest != payload["sha256"]:
            raise TelegramOutboxIntegrityError(f"staged file integrity mismatch: {state['id']}")

    def get(self, idempotency_key: str, *, verify_file: bool = True,
            confirm_intent: bool = False) -> dict[str, Any] | None:
        key = _key(idempotency_key)
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is not None and confirm_intent:
                journal = self._event_path(state["id"])
                with journal.open("rb") as stream:
                    os.fsync(stream.fileno())
                _fsync_directory(journal.parent)
            return self._public(state, verify_file=verify_file) if state else None

    def _state_cached_locked(self, path: Path) -> dict[str, Any] | None:
        """Состояние записи из кэша по подписи файла; иначе — полное чтение.

        Кэшируется копия (`_apply_event` возвращает новые словари, но вызывающие
        `_public()` их не мутируют); терминальные записи (accepted/dead_letter) меняются
        только карантином — тогда меняется и подпись."""
        try:
            stat = path.stat()
        except OSError:
            self._state_cache.pop(path.name, None)
            return self._load_state_locked(path)
        signature = (int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_ino))
        cached = self._state_cache.get(path.name)
        if cached is not None and cached[0] == signature:
            state = cached[1]
            return dict(state) if state is not None else None
        state = self._load_state_locked(path)
        try:
            after = path.stat()
            signature = (int(after.st_mtime_ns), int(after.st_size), int(after.st_ino))
        except OSError:
            self._state_cache.pop(path.name, None)
            return state
        self._state_cache[path.name] = (signature, dict(state) if state is not None else None)
        return state

    def ready(self, idempotency_key: str, *, now: float | None = None) -> bool:
        """Check authoritative state and the retry deadline."""
        current = _finite_number(self.clock() if now is None else now, "ready time")
        with self._guard():
            state = self._state_for_key_locked(_key(idempotency_key))
            return bool(state and state["state"] in {"pending", "retry"}
                        and current >= max(state["not_before"],
                                           float(state["next_attempt_at"])))

    def _entry_paths(self) -> list[Path]:
        """Файлы записей журнала по имени.

        08.11 (Claude): было `sorted(glob)` — сортировка Path сравнивает разобранные
        части пути и на ~8,6 тыс. записей была крупнейшей статьёй периодики
        `_direct_outbox_once` (раз в 15 с, под замком журнала). Каталог один, поэтому
        порядок по имени тот же; вызывающие всё равно пересортировывают свой итог по
        времени и id."""
        return sorted(self.entries_dir.glob("*.jsonl"), key=lambda path: path.name)

    def pending(
        self, *, due_only: bool = False, now: float | None = None,
        verify_files: bool = True, skip_unreadable: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        current = _finite_number(self.clock() if now is None else now, "pending time")
        with self._guard():
            states: list[dict[str, Any]] = []
            for path in self._entry_paths():
                try:
                    state = self._state_cached_locked(path)
                    if state is None or state["state"] not in {"pending", "retry"}:
                        continue
                    if due_only and max(float(state["next_attempt_at"]), state["not_before"]) > current:
                        continue
                    states.append(self._public(state, verify_file=verify_files))
                except TelegramOutboxIntegrityError:
                    if not skip_unreadable:
                        raise
        return tuple(sorted(states, key=lambda row: (row["created_at"], row["id"])))

    def dead_letters(self, *, verify_files: bool = False,
                     skip_unreadable: bool = False) -> tuple[dict[str, Any], ...]:
        with self._guard():
            states = []
            for path in self._entry_paths():
                try:
                    state = self._state_cached_locked(path)
                    if state is not None and state["state"] == "dead_letter":
                        states.append(self._public(state, verify_file=verify_files))
                except TelegramOutboxIntegrityError:
                    if not skip_unreadable:
                        raise
        return tuple(sorted(states, key=lambda row: (row["updated_at"], row["id"])))

    def accepted(self, *, verify_files: bool = False,
                 exclude_keys: Iterable[str] = (), skip_unreadable: bool = False) -> tuple[dict[str, Any], ...]:
        """Enumerate durable network receipts for cross-ledger reconciliation.

        `exclude_keys` — записи, которые вызывающий уже сверил: им не нужна публичная
        копия (`_public` — полный JSON-круг на каждую). 08.11: периодика раз в 15 с
        копировала все ~8,5 тыс. принятых записей, чтобы тут же их пропустить."""

        skip = frozenset(str(key) for key in exclude_keys)
        with self._guard():
            states = []
            for path in self._entry_paths():
                try:
                    state = self._state_cached_locked(path)
                    if (state is not None and state["state"] == "accepted"
                            and not (skip and str(state.get("key") or "") in skip)):
                        states.append(self._public(state, verify_file=verify_files))
                except TelegramOutboxIntegrityError:
                    if not skip_unreadable:
                        raise
        return tuple(sorted(states, key=lambda row: (row["updated_at"], row["id"])))

    def begin_attempt(self, idempotency_key: str) -> dict[str, Any]:
        key = _key(idempotency_key)
        with self._guard():
            if self._event_path(_entry_id(key)) in self._unreadable_at_recovery:
                raise TelegramOutboxIntegrityError("startup recovery has not read this outbox journal")
            state = self._state_for_key_locked(key)
            if state is None:
                raise KeyError(key)
            if state["state"] in {"accepted", "dead_letter"}:
                return self._public(state)
            if state["state"] == "in_flight":
                raise TelegramOutboxConflict("Telegram outbox attempt is already in flight")
            current = _finite_number(self.clock(), "attempt time")
            if current < max(state["not_before"], float(state["next_attempt_at"])):
                return self._public(state)
            row = self._new_event(state["id"], "attempt", {
                "attempt": int(state["attempts"]) + 1,
            })
            try:
                self._append_event_locked(self._event_path(state["id"]), row)
            except OSError as exc:
                raise TelegramOutboxAttemptWriteError(row["event_id"]) from exc
            return self._public(self._apply_event(state, row))

    def mark_accepted(
        self, idempotency_key: str, *, message_id: int | str,
        random_id: int | str | None = None,
    ) -> dict[str, Any]:
        key = _key(idempotency_key)
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is None:
                raise KeyError(key)
            message = _telegram_id(message_id, "message_id", positive=True)
            random_value = state["random_id"] if random_id is None else _telegram_id(
                random_id, "random_id", positive=False
            )
            receipt = {"message_id": message, "random_id": random_value,
                       **self._file_receipt_proof(state)}
            if state["state"] == "accepted":
                stored = dict(state["receipt"] or {})
                # Расписка, выписанная до 13.08, короче нынешней — но она про ту же
                # отправку. Сверяем её по тем полям, которые в ней БЫЛИ; дописывать
                # заднем числом нечего, а объявлять конфликт — значит уронить
                # восстановление на уже доставленном файле.
                if stored != receipt and any(
                        key_name not in receipt or receipt[key_name] != value
                        for key_name, value in stored.items()):
                    raise TelegramOutboxConflict("accepted receipt is immutable")
                return self._public(state)
            if random_value != state["random_id"]:
                raise TelegramOutboxConflict("accepted random_id does not match intent")
            row = self._new_event(state["id"], "accepted", receipt)
            self._append_event_locked(self._event_path(state["id"]), row)
            return self._public(self._apply_event(state, row))

    def _retry_row(
        self, state: dict[str, Any], error_text: str, current: float,
        retry_after_seconds: float | None,
    ) -> dict[str, Any]:
        attempt = int(state["attempts"]) + 1
        if self.max_attempts is not None and attempt >= self.max_attempts:
            return self._new_event(state["id"], "dead_letter", {
                "reason": error_text, "attempts": attempt, "automatic": True,
            })
        if retry_after_seconds is None:
            delay = min(
                self.max_backoff_seconds,
                self.base_backoff_seconds * (2 ** min(attempt - 1, 62)),
            )
        else:
            delay = max(
                0.0,
                min(
                    self.max_backoff_seconds,
                    _finite_number(retry_after_seconds, "retry_after_seconds"),
                ),
            )
        return self._new_event(state["id"], "retry", {
            "attempt": attempt,
            "error": error_text,
            "delay_seconds": delay,
            "next_attempt_at": current + delay,
        })

    def record_retry(
        self, idempotency_key: str, error: object, *,
        retry_after_seconds: float | None = None, now: float | None = None,
        expected_attempt: str | None = None,
    ) -> dict[str, Any]:
        key = _key(idempotency_key)
        error_text = str(error or "unknown Telegram send failure").replace("\x00", "")[:4000]
        if not error_text:
            error_text = "unknown Telegram send failure"
        current = _finite_number(self.clock() if now is None else now, "retry time")
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is None:
                raise KeyError(key)
            if state["state"] in {"accepted", "dead_letter"}:
                return self._public(state)
            if expected_attempt is not None and (
                    (state.get("attempt_event_id") or "") if state["state"] == "in_flight" else ""
                    ) != expected_attempt:
                return self._public(state)
            row = self._retry_row(state, error_text, current, retry_after_seconds)
            state = self._publish_failure_locked(state, row)
            return self._public(state)

    def recover_attempt(
        self, idempotency_key: str, attempt_event_id: str, error: object, *,
        prewire: bool = False, startup_report: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        key = _key(idempotency_key)
        error_text = str(error or "Telegram attempt recovery")[:4000]
        current = _finite_number(self.clock(), "recovery time")
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is None:
                return None, False
            if state.get("attempt_event_id") != attempt_event_id:
                return self._public(state), False
            if startup_report is not None:
                # The caller holds the matching queued card's lock. Never let a
                # stale opening snapshot release a live successor or a receipt.
                if (not prewire or state["state"] != "in_flight" or state["attempts"]
                        or self._startup_report_attempts.get(key) != startup_report
                        or self._public(state) != startup_report):
                    return self._public(state), False
            if state["state"] == "dead_letter":
                return self._public(state), True
            if state["state"] != "in_flight":
                return self._public(state), False
            if prewire:
                row = self._new_event(state["id"], "released", {
                    "reason": error_text, "next_attempt_at": current,
                })
            else:
                row = self._retry_row(state, error_text, current, None)
            state = self._publish_failure_locked(state, row)
            self._startup_report_attempts.pop(key, None)
            return self._public(state), True

    def cancel(self, idempotency_key: str, reason: str) -> dict[str, Any]:
        key = _key(idempotency_key)
        reason_value = _optional_body_text(reason, "dead-letter reason", maximum=4000)
        if not reason_value:
            raise TelegramOutboxValidationError("dead-letter reason must not be empty")
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is None:
                raise KeyError(key)
            if state["state"] in {"accepted", "dead_letter", "in_flight"}:
                return self._public(state)
            row = self._new_event(state["id"], "dead_letter", {
                "reason": reason_value, "attempts": state["attempts"], "automatic": False,
            })
            return self._public(self._publish_failure_locked(state, row))

    def dead_letter(self, idempotency_key: str, reason: str, *,
                    expected_attempt: str | None = None, settle: bool = False) -> dict[str, Any]:
        key = _key(idempotency_key)
        reason_value = _optional_body_text(reason, "dead-letter reason", maximum=4000)
        if not reason_value:
            raise TelegramOutboxValidationError("dead-letter reason must not be empty")
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is None:
                raise KeyError(key)
            if state["state"] in {"accepted", "dead_letter"}:
                return self._public(state)
            if expected_attempt and state.get("attempt_event_id") != expected_attempt:
                return self._public(state)
            if expected_attempt == "" and state["state"] == "in_flight":
                return self._public(state)
            row = self._new_event(state["id"], "dead_letter", {
                "reason": reason_value, "attempts": state["attempts"], "automatic": False,
            })
            state = self._publish_failure_locked(state, row, settle=settle)
            return self._public(state)

    def _settlement_path(self, entry_id: str) -> Path:
        return self.settlements_dir / (entry_id + ".json")

    def _publish_failure_locked(self, state: dict[str, Any], row: dict[str, Any],
                                *, settle: bool = True) -> dict[str, Any]:
        if settle and row["kind"] == "dead_letter":
            # Prepare before the state transition. A marker without the exact
            # journal event remains inert, including after a rollback.
            identity = row["event_id"]
            path = self._settlement_path(state["id"])
            _atomic_bytes(path, json.dumps({"event_id": identity, "settled": False}).encode())
            self._unsettled_dead_letters[state["key"]] = identity
        self._append_event_locked(self._event_path(state["id"]), row)
        return self._apply_event(state, row)

    def _track_dead_letter_locked(self, state: dict[str, Any]) -> bool:
        identity = state.get("dead_letter_event_id")
        if identity:
            try:
                path = self._settlement_path(state["id"])
                if path.is_symlink():
                    raise ValueError("settlement marker must be an ordinary file")
                marker = _unique_json(path.read_bytes())
            except FileNotFoundError:
                return False
            except (OSError, ValueError, UnicodeError):
                # The canonical terminal outcome still stands. Its idempotent
                # sinks can repair this one marker without blocking other rows.
                self._unsettled_dead_letters[state["key"]] = identity
                return False
            if marker.get("event_id") == identity:
                if marker.get("settled") is not True:
                    self._unsettled_dead_letters[state["key"]] = identity
                return marker.get("settled") is True
        return False

    def unsettled_dead_letters(self) -> tuple[dict[str, Any], ...]:
        with self._guard():
            pending = []
            for key, identity in tuple(self._unsettled_dead_letters.items()):
                try:
                    state = self._state_for_key_locked(key)
                except TelegramOutboxIntegrityError:
                    continue
                if state and state.get("dead_letter_event_id") == identity:
                    pending.append(self._public(state))
                else:
                    self._unsettled_dead_letters.pop(key, None)
            return tuple(pending)

    def settle_dead_letter(self, idempotency_key: str, identity: str) -> None:
        key = _key(idempotency_key)
        with self._guard():
            state = self._state_for_key_locked(key)
            if (not state or state.get("dead_letter_event_id") != identity
                    or self._unsettled_dead_letters.get(key) != identity):
                return
            _atomic_bytes(self._settlement_path(state["id"]),
                          json.dumps({"event_id": identity, "settled": True}).encode())
            self._unsettled_dead_letters.pop(key, None)

    def requeue(self, idempotency_key: str, *, reason: str) -> dict[str, Any]:
        key = _key(idempotency_key)
        reason_value = _strict_text(reason, "requeue reason", maximum=1000)
        with self._guard():
            state = self._state_for_key_locked(key)
            if state is None:
                raise KeyError(key)
            if state["state"] != "dead_letter":
                return self._public(state)
            row = self._new_event(state["id"], "requeue", {"reason": reason_value})
            self._append_event_locked(self._event_path(state["id"]), row)
            return self._public(self._apply_event(state, row), verify_file=True)

    def _defer_report_locked(self, state: dict[str, Any], *, opening: bool) -> bool:
        # A report has a second, durable wire door on its card. The generic
        # startup pass cannot distinguish resolution from send, and must not
        # take the card lock under the outbox lock. Leave the marker intact.
        if (state["state"] != "in_flight" or state["purpose"] != CONTINUITY_REPORT_PURPOSE
                or not state["key"].startswith(CONTINUITY_REPORT_PREFIX)):
            return False
        if opening:
            self._startup_report_attempts[state["key"]] = self._public(state)
        return True

    def held_recovery_attempts(self) -> dict[str, str]:
        """Retry startup reads and return exact attempts still needing settlement."""
        with _LOCAL_LOCK:
            if not self._unreadable_at_recovery:
                return self._held_recovery_attempts.copy()
        with self._guard():
            for path in tuple(self._unreadable_at_recovery):
                if path.is_symlink():
                    continue
                try:
                    state = self._load_state_locked(path)
                except TelegramOutboxIntegrityError:
                    continue
                settled = state is not None and self._track_dead_letter_locked(state)
                # First successful startup read. begin_attempt rejects this
                # path until we discard it here under the same lock.
                if state is not None and self._defer_report_locked(state, opening=True):
                    self._unreadable_at_recovery.discard(path)
                    continue
                if state is not None and state.get('attempt_event_id') and (
                        state['state'] == 'in_flight' or
                        (state['state'] == 'dead_letter' and state['last_error'] in _RECOVERY_DEAD_LETTER_REASONS
                         and not settled)):
                    self._held_recovery_attempts[state['key']] = state['attempt_event_id']
                self._unreadable_at_recovery.discard(path)
            return self._held_recovery_attempts.copy()

    def clear_held_recovery_attempt(self, key: str, attempt_event_id: str) -> None:
        with _LOCAL_LOCK:
            if self._held_recovery_attempts.get(key) == attempt_event_id:
                del self._held_recovery_attempts[key]

    def recover(self) -> dict[str, int]:
        """Repair journals and quarantine orphan/torn artifacts without deleting evidence."""
        return self._recover(opening=False)

    def _recover(self, *, opening: bool) -> dict[str, int]:
        with self._guard():
            states: list[dict[str, Any]] = []
            held_blobs: set[str] = set()
            quarantined_before = len(list(self.quarantine_dir.glob("*.json")))
            for path in list(self.entries_dir.iterdir()):
                if path.is_symlink() or not path.is_file() or not re.fullmatch(
                    r"outbox-[0-9a-f]{64}\.jsonl", path.name
                ):
                    self._quarantine_path_locked(path, "unexpected journal artifact")
                    continue
                try:
                    state = self._load_state_locked(path)
                except TelegramOutboxIntegrityError:
                    # The unrepaired journal stays fail-closed and unreadable; it must
                    # not hide healthy neighbours or prevent their receipt recovery.
                    # Its staged payload is held evidence too, not an orphan: a later
                    # successful durability confirmation must be able to resume it.
                    held_blobs.add(f"{path.name[:-6]}.blob")
                    self._unreadable_at_recovery.add(path)
                    continue
                first_read = opening or path in self._unreadable_at_recovery
                self._unreadable_at_recovery.discard(path)
                if state is not None:
                    if state["state"] == "in_flight" and not self._defer_report_locked(state, opening=first_read):
                        row = self._retry_row(
                            state,
                            STARTUP_RECOVERY_REASON,
                            _finite_number(self.clock(), "recovery time"),
                            None,
                        )
                        try:
                            state = self._publish_failure_locked(state, row)
                        except OSError:
                            # Recovery of one interrupted attempt may be unwritable while
                            # its healthy neighbours remain usable. Keep this journal (and
                            # any staged payload) held for a later recovery pass instead of
                            # aborting the whole outbox opening or receipt reconciliation.
                            held_blobs.add(f"{state['id']}.blob")
                            self._held_recovery_attempts[state["key"]] = state["attempt_event_id"]
                            continue
                    settled = self._track_dead_letter_locked(state)
                    if (state['state'] == 'dead_letter' and state['last_error'] in _RECOVERY_DEAD_LETTER_REASONS
                            and not settled
                            and state.get('attempt_event_id')):
                        self._held_recovery_attempts[state['key']] = state['attempt_event_id']
                    states.append(state)
            referenced = {
                f"{state['id']}.blob" for state in states if state["kind"] == "file"
            } | held_blobs
            for path in list(self.files_dir.iterdir()):
                if path.name not in referenced or path.is_symlink() or not path.is_file():
                    self._quarantine_path_locked(path, "orphan or invalid staged artifact")
            quarantined_after = len(list(self.quarantine_dir.glob("*.json")))
            return {
                "entries": len(states),
                "pending": sum(s["state"] in {"pending", "retry"} for s in states),
                "accepted": sum(s["state"] == "accepted" for s in states),
                "dead_letters": sum(s["state"] == "dead_letter" for s in states),
                "quarantined": max(0, quarantined_after - quarantined_before),
            }

    def quarantine_records(self) -> tuple[dict[str, Any], ...]:
        records: list[dict[str, Any]] = []
        with self._guard():
            for path in sorted(self.quarantine_dir.glob("*.json")):
                try:
                    row = _unique_json(path.read_bytes())
                except (OSError, ValueError, UnicodeError):
                    continue
                if row.get("schema") == "praxis.telegram.outbox.quarantine.v1":
                    records.append(row)
        return tuple(records)


__all__ = [
    "DEFAULT_BASE_BACKOFF_SECONDS",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_BACKOFF_SECONDS",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_TEXT_BYTES",
    "EVENT_SCHEMA",
    "TelegramOutbox",
    "TelegramOutboxAttemptWriteError",
    "TelegramOutboxConflict",
    "TelegramOutboxError",
    "TelegramOutboxIntegrityError",
    "TelegramOutboxSecurityError",
    "TelegramOutboxValidationError",
    "stable_random_id",
]
