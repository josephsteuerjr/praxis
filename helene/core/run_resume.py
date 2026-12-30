"""Pure recovery planning for durable Praxis runs.

The planner in this module is intentionally unable to resume anything.  It
does not call an LLM, Telegram, a tool implementation, or a process API.  It
only reduces the public, durable :class:`run_manager.RunManager` views into a
strict hand-off plan for an executor which owns those effects.

The important boundary is that a persisted ``telegram.deliver`` intent is
always transport-owned.  Model execution must never author the answer again
once that intent exists.  Conversely, an owner pause/cancel is never converted
to an automatic resume merely because a usable checkpoint also exists.

⚠ ВТОРАЯ ГРАНИЦА, И ОНА ПРО ТО ЖЕ САМОЕ С ДРУГОЙ СТОРОНЫ. «Терминальный текст модели
подлежит доставке» верно ровно для тех ходов, где мой текст И БЫЛ сообщением. В чате,
рождённом контрактом руки `reply`, реплика уходит рукой (свой покалловый exact-once
ключ), а последний текст хода — ЗАМЕТКА себе. Доставить её значит сказать человеку то,
чего я ему не говорила, — и рестарт делал бы это на каждом обрыве. Планировщик
спрашивает об этом не живой рычаг, а расписку самого хода: была ли рука `reply` в его
точном входе модели. Рычаг решает, каким контрактом рождаются НОВЫЕ ходы; уже лежащий
durable-ран знает свой контракт сам, и опущенный после его рождения рычаг не имеет
права переписать смысл того, что уже записано.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, Sequence

from run_context import RunContext
from run_manager import TOOL_OUTCOME_KINDS
import tool_offerings
import work_loop
import frame_language


PLAN_SCHEMA = "praxis.run.resume-plan.v1"
CHECKPOINT_SCHEMA = "praxis.tool-loop-checkpoint.v1"
CHECKPOINT_SCHEMA_V2 = "praxis.tool-loop-checkpoint.v2"
RESULT_SCHEMA = "praxis.result-ref.v1"
EVENT_SCHEMA = "praxis.run.event.v1"
STATUS_SCHEMA = "praxis.run.status.v1"
TOOL_RESULT_METADATA_SCHEMA = "praxis.tool-result.metadata.v1"
OUTBOUND_GUARD_SCHEMA = "praxis.outbound-guard-result.v3"
PREVIOUS_OUTBOUND_GUARD_SCHEMA = "praxis.outbound-guard-result.v2"
OUTBOUND_GUARD_CALL_PREFIX = "outbound-guard-v2"
LEGACY_OUTBOUND_GUARD_CALL_PREFIX = "outbound-guard"
LEGACY_OUTBOUND_GUARD_SCHEMA = "praxis.outbound-guard-result.v1"
OUTBOUND_GUARD_INPUT_SCHEMA = "praxis.outbound-guard-input.v1"

# These guard one recovery reconstruction, not the live execution loop.  A run
# may make as many tool calls as needed; if its durable history eventually
# exceeds one planning pass, recovery stops explicitly instead of exhausting
# the process.  The owner can raise the budgets for a deliberate audit/replay.
DEFAULT_MAX_EVIDENCE_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_EVENTS = 250_000
DEFAULT_MAX_PLANNING_SECONDS = 60.0

# Метка в диагностике плана: «работа ждёт СВОЕГО срока», а не «работа застряла». Разница
# не косметическая — за «застряла» полагается растущая отсрочка, и ожидание, назначенное её
# же словом, накапливало бы себе наказание до часа сверху.
WAIT_NOT_DUE = "work_wait_not_due"

# Метка в диагностике плана: «терминальный текст этого хода — заметка, а не сообщение».
# Ставится только там, где доставлять действительно нечего: чат-ход контракта руки без
# единой точки продолжения, то есть без единого вызова инструмента. Такой ход — моё
# молчание, и он подлежит не доставке, а закрытию. Метка машинная: по ней вызывающий
# отличает «нечего доставлять» от «нечем продолжать», не сличая прозу причины.
CHAT_NOTE_NOT_A_MESSAGE = "chat_note_not_a_message"

# Имя руки, которой под новым контрактом уходит моя реплика. Здесь оно нужно не чтобы
# её звать, а чтобы УЗНАТЬ по точному входу модели, каким контрактом рождён этот ход.
REPLY_HAND = "reply"

PlanKind = Literal[
    "transport_owned",
    "authored_output",
    "checkpoint_control",
    "continue_checkpoint",
    "replay_model_tool_response",
    "blocked",
    "in_doubt",
    "not_resumable",
]
ToolState = Literal["pending_start", "completed", "outstanding"]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RESULT_ID = re.compile(r"^result-(\d{4,12})$")
_RESULT_NAME = re.compile(r"^(\d{4,12})-[A-Za-z0-9_.-]+\.(?:log|bin)$")
_QUEUE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MIME = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;[^\r\n]*)?$")
_TERMINAL = frozenset({"done", "cancelled", "failed"})
_KNOWN_STATUSES = frozenset({
    "pending", "running", "paused", "blocked", "in_doubt",
    "done", "cancelled", "failed",
})
# ⚠ ЭТО НАСЛЕДИЕ, А НЕ ПРОТОКОЛ, И ОНО СТОИЛО ЕЙ ДВУХ СЛОВ ИЗ ТРЁХ.
# Множество дословных английских строк было ЕДИНСТВЕННЫМ способом узнать «эту паузу можно
# продолжить». Пока паузу ставил только код, это работало. 11.08 рычаг рабочего хода
# подняли — и её собственное «жду» стало паузой с причиной по-русски, в множество не
# входящей: план `blocked`, noop без эффекта, работа не поднимается уже никогда.
# Теперь решение принимает машинная запись `details.pause_kind` (см. `work_loop`), а этот
# набор остаётся ТОЛЬКО ради событий, записанных до 12.08: переписывать историю задним
# числом нельзя, а читать её надо.
_RECOVERY_PAUSE_REASONS = frozenset({
    "process restarted; no uncertain side effect observed",
    "recovery executor stopped before transport intent",
})
_DIRECT_OUTBOX_PAUSE = re.compile(
    # PASS 30 Этап 2: narrate — третий законный хозяин direct-outbox паузы
    # (расширение альтернативой; существующие строки-протоколы не тронуты)
    #
    # ⚠ 15.08: `reply` — ЧЕТВЁРТЫЙ, и без него ждущая реплика вставала насмерть. Причину
    # паузы строит тул-цикл ИМЕНЕМ РУКИ (`f"durable {b['name']} intent awaits Telegram
    # acceptance"`, agent.py:13356 и agent.py:11467), а под контрактом руки моя речь идёт
    # именно `reply`. Имени здесь не было — значит пауза «сообщение отдано в durable-очередь,
    # приёмка Telegram ещё не подтверждена» не узнавалась как автоматическая (в `details`
    # лежат только call_id/idempotency_key, машинного `pause_kind` там нет), ход проваливался
    # в ветку ЧЕЛОВЕЧЕСКОЙ паузы и ждал durable-авторизации владельца — при сообщении,
    # которое очередь вот-вот дошлёт сама.
    r"^durable (?:send_message|send_file|send_media|narrate|reply) intent awaits Telegram acceptance$"
)
_ALLOWED_OUTBOUND_KINDS = frozenset({"photo", "audio", "document"})
_ALLOWED_OUTBOUND_SCOPES = frozenset({
    "owner", "family", "known", "unknown", "group",
})


class ResumeEvidenceError(ValueError):
    """Durable evidence is incomplete, inconsistent, or tampered with."""


@dataclass(slots=True)
class _EvidenceBudget:
    """Cumulative, side-effect-free bounds for one recovery reconstruction."""

    max_bytes: int
    deadline_monotonic: float
    used_bytes: int = 0
    seen_results: set[tuple[str, str, str]] = field(default_factory=set)
    seen_outbound: set[tuple[object, ...]] = field(default_factory=set)
    verified_outbound: set[tuple[object, ...]] = field(default_factory=set)

    def check_time(self, phase: str) -> None:
        if time.monotonic() > self.deadline_monotonic:
            raise ResumeEvidenceError(
                f"planning-time budget exceeded while {phase}"
            )

    def consume(self, count: int, phase: str) -> None:
        self.check_time(phase)
        amount = _integer(count, f"{phase}.bytes", minimum=0)
        projected = self.used_bytes + amount
        if projected > self.max_bytes:
            raise ResumeEvidenceError(
                f"cumulative evidence byte budget exceeded while {phase} "
                f"({projected} > {self.max_bytes})"
            )
        self.used_bytes = projected

    def account_events(self, events: Sequence[dict]) -> None:
        for index, row in enumerate(events, 1):
            size = len(json.dumps(
                row, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")) + 1
            self.consume(size, f"event evidence at row {index}")

    def reserve_result(self, run_id: str, ref: dict) -> None:
        key = (
            run_id,
            str(ref.get("result_id") or ""),
            str(ref.get("sha256") or ""),
        )
        if key in self.seen_results:
            self.check_time(f"rechecking {key[1]}")
            return
        self.consume(
            _integer(ref.get("size"), "ResultRef.size"),
            f"reading result evidence {key[1]}",
        )
        self.seen_results.add(key)

    def reserve_outbound(self, path: Path, size: int, digest: str,
                         identity: tuple[int, ...]) -> tuple[object, ...]:
        """Reserve one unique filesystem snapshot and return its cache key."""
        key: tuple[object, ...] = (
            os.path.normcase(str(path)), size, digest, *identity,
        )
        if key in self.seen_outbound:
            self.check_time(f"rechecking outbound evidence {path.name}")
            return key
        self.consume(size, f"reading outbound evidence {path.name}")
        self.seen_outbound.add(key)
        return key

    def outbound_is_verified(self, key: tuple[object, ...]) -> bool:
        self.check_time("reusing verified outbound evidence")
        return key in self.verified_outbound

    def mark_outbound_verified(self, key: tuple[object, ...]) -> None:
        self.check_time("recording verified outbound evidence")
        self.verified_outbound.add(key)


class RunManagerReader(Protocol):
    """Read-only public surface consumed by :func:`plan_resume`."""

    def manifest(self, run_id: str) -> dict: ...
    def status(self, run_id: str, *, max_events: int | None = None,
               max_bytes: int | None = None,
               deadline_monotonic: float | None = None) -> dict: ...
    def context(self, run_id: str) -> RunContext: ...
    def events(self, run_id: str, *, strict: bool = False,
               max_events: int | None = None,
               max_bytes: int | None = None,
               deadline_monotonic: float | None = None) -> list[dict]: ...
    def outstanding_tools(self, run_id: str, *, max_events: int | None = None,
                          max_bytes: int | None = None,
                          deadline_monotonic: float | None = None) -> dict[str, dict]: ...
    def read_result(self, run_id: str, result: str, *, byte_offset: int = 0,
                    byte_limit: int = 65536, line_start: int | None = None,
                    line_count: int | None = None, verify_sha256: bool = True,
                    deadline_monotonic: float | None = None) -> dict: ...


@dataclass(frozen=True, slots=True)
class OutboundDescriptor:
    """Hash-verified outbound state restored from a checkpoint, not queued."""

    kind: str
    path: str
    mime: str
    size: int
    target_chat_id: str | int
    scope: str
    caption: str
    reply_to_message_id: str | int | None
    voice_note: bool
    queue_id: str
    run_id: str
    sha256: str
    guard_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "path": self.path,
            "mime": self.mime,
            "size": self.size,
            "target_chat_id": self.target_chat_id,
            "scope": self.scope,
            "caption": self.caption,
            "reply_to_message_id": self.reply_to_message_id,
            "voice_note": self.voice_note,
            "queue_id": self.queue_id,
            "run_id": self.run_id,
            "sha256": self.sha256,
            "guard_note": self.guard_note,
        }


@dataclass(frozen=True, slots=True)
class ToolCallResume:
    """One exact tool block and its durable execution state."""

    call_id: str
    name: str
    input: dict[str, Any]
    state: ToolState
    replayable: bool = False
    replay_basis: str = ""
    result_ref: dict[str, Any] | None = None
    closing_word: dict[str, str] | None = None
    closing_refused: bool = False  # Verified inert receipt, never a closing word.

    def as_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "name": self.name,
            "input": copy.deepcopy(self.input),
            "state": self.state,
            "replayable": self.replayable,
            "replay_basis": self.replay_basis,
            "result_ref": copy.deepcopy(self.result_ref),
            **({"closing_word": dict(self.closing_word)} if self.closing_word else {}),
            **({"closing_refused": True} if self.closing_refused else {}),
        }


@dataclass(frozen=True, slots=True)
class ResumePlan:
    """A side-effect-free, revision-bound instruction for a future executor."""

    run_id: str
    kind: PlanKind
    status: str
    reason: str
    revision: int
    event_seq: int
    auto_resume: bool = False
    context: RunContext | None = None
    transport_intent: dict[str, Any] | None = None
    model_input: dict[str, Any] | None = None
    model_output: dict[str, Any] | None = None
    checkpoint: dict[str, Any] | None = None
    outbound: tuple[OutboundDescriptor, ...] = ()
    tool_calls: tuple[ToolCallResume, ...] = ()
    diagnostics: tuple[str, ...] = field(default_factory=tuple)
    schema: str = PLAN_SCHEMA
    # In-process proof for the continuation callback, not a durable plan field
    # or a list of calls to dispatch. Includes acceptances from nested hands.
    closing_words: tuple[tuple[str, dict[str, str]], ...] = field(default=(), repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "run_id": self.run_id,
            "kind": self.kind,
            "status": self.status,
            "reason": self.reason,
            "revision": self.revision,
            "event_seq": self.event_seq,
            "auto_resume": self.auto_resume,
            "context": self.context.to_dict() if self.context is not None else None,
            "transport_intent": copy.deepcopy(self.transport_intent),
            "model_input": copy.deepcopy(self.model_input),
            "model_output": copy.deepcopy(self.model_output),
            "checkpoint": copy.deepcopy(self.checkpoint),
            "outbound": [item.as_dict() for item in self.outbound],
            "tool_calls": [item.as_dict() for item in self.tool_calls],
            "diagnostics": list(self.diagnostics),
        }


def _integer(value: Any, field_name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ResumeEvidenceError(f"{field_name} must be an integer")
    if value < minimum:
        raise ResumeEvidenceError(f"{field_name} must be >= {minimum}")
    return value


def _validate_result_ref(run_id: str, ref: Any, *, require_json: bool = False) -> dict:
    if not isinstance(ref, dict) or ref.get("schema") != RESULT_SCHEMA:
        raise ResumeEvidenceError("invalid ResultRef schema")
    normalized = copy.deepcopy(ref)
    if str(normalized.get("run_id") or "") != run_id:
        raise ResumeEvidenceError("ResultRef belongs to another run")
    result_id = str(normalized.get("result_id") or "")
    result_match = _RESULT_ID.fullmatch(result_id)
    path = str(normalized.get("path") or "")
    if "\\" in path or path.count("/") != 1 or not path.startswith("results/"):
        raise ResumeEvidenceError("ResultRef path is not a strict results/<file> path")
    filename = path.removeprefix("results/")
    name_match = _RESULT_NAME.fullmatch(filename)
    if result_match is None or name_match is None:
        raise ResumeEvidenceError("ResultRef id/path is malformed")
    if result_match.group(1) != name_match.group(1) or int(result_match.group(1)) < 1:
        raise ResumeEvidenceError("ResultRef id does not match its path")
    digest = str(normalized.get("sha256") or "")
    if not _SHA256.fullmatch(digest):
        raise ResumeEvidenceError("ResultRef sha256 is malformed")
    _integer(normalized.get("size"), "ResultRef.size", minimum=0)
    media_type = str(normalized.get("media_type") or "")
    if not media_type or "\r" in media_type or "\n" in media_type:
        raise ResumeEvidenceError("ResultRef media_type is malformed")
    if require_json:
        if media_type.split(";", 1)[0].strip().lower() != "application/json":
            raise ResumeEvidenceError("JSON evidence has a non-JSON media type")
        if normalized.get("encoding") != "utf-8":
            raise ResumeEvidenceError("JSON evidence is not declared as UTF-8")
    if "call_id" in normalized and (not isinstance(normalized["call_id"], str)
                                    or not normalized["call_id"]):
        raise ResumeEvidenceError("ResultRef call_id is malformed")
    return normalized


def _validate_inline(ref: dict, payload: bytes) -> None:
    inline = ref.get("inline")
    if not isinstance(inline, dict):
        raise ResumeEvidenceError("ResultRef inline projection is missing")
    if ref.get("encoding") == "utf-8":
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResumeEvidenceError("UTF-8 ResultRef contains invalid bytes") from exc
        if ref.get("line_count") != len(text.splitlines()):
            raise ResumeEvidenceError("ResultRef line_count does not match its payload")
        head = inline.get("head")
        tail = inline.get("tail")
        truncated = inline.get("truncated")
        omitted = inline.get("omitted_chars")
        if not isinstance(head, str) or not isinstance(tail, str) or not isinstance(truncated, bool):
            raise ResumeEvidenceError("text ResultRef inline projection is malformed")
        if not truncated:
            if head != text or tail != "" or _integer(omitted, "inline.omitted_chars") != 0:
                raise ResumeEvidenceError("untruncated ResultRef inline text does not match")
        else:
            omitted_count = _integer(omitted, "inline.omitted_chars")
            if (not text.startswith(head) or not text.endswith(tail)
                    or len(head) + len(tail) + omitted_count != len(text)):
                raise ResumeEvidenceError("truncated ResultRef inline text does not match")


def read_full_result_bytes(manager: RunManagerReader, run_id: str, ref: dict, *,
                           max_bytes: int = 64 * 1024 * 1024,
                           budget: _EvidenceBudget | None = None) -> bytes:
    """Read and hash-check a complete ResultRef via public cursor APIs only."""

    checked = _validate_result_ref(run_id, ref)
    size = _integer(checked["size"], "ResultRef.size")
    cap = _integer(max_bytes, "max_bytes", minimum=1)
    if size > cap:
        raise ResumeEvidenceError(f"ResultRef exceeds planner cap ({size} > {cap})")
    if budget is not None:
        budget.reserve_result(run_id, checked)
    offset = 0
    chunks: list[bytes] = []
    while True:
        if budget is not None:
            budget.check_time(f"reading result evidence {checked['result_id']}")
        page = manager.read_result(
            run_id, checked["result_id"], byte_offset=offset,
            byte_limit=min(4 * 1024 * 1024, max(1, size - offset)),
            verify_sha256=False,
            deadline_monotonic=(budget.deadline_monotonic if budget is not None else None),
        )
        if not isinstance(page, dict) or page.get("mode") != "bytes":
            raise ResumeEvidenceError("RunManager returned a non-byte result cursor")
        if str(page.get("run_id") or "") != run_id:
            raise ResumeEvidenceError("result cursor crossed run boundary")
        if str(page.get("path") or "") != checked["path"]:
            raise ResumeEvidenceError("result cursor path changed")
        # A manager may still include a cached/full-file digest, but recovery
        # does not require one per page.  The one assembled payload is hashed
        # below against the durable ResultRef.
        page_digest = page.get("sha256")
        if page_digest not in (None, "") and str(page_digest) != checked["sha256"]:
            raise ResumeEvidenceError("result cursor checksum differs from ResultRef")
        if _integer(page.get("size"), "cursor.size") != size:
            raise ResumeEvidenceError(
                "result cursor size or checksum differs from ResultRef"
            )
        if _integer(page.get("offset"), "cursor.offset") != offset:
            raise ResumeEvidenceError("result cursor offset is discontinuous")
        encoded = page.get("data_base64")
        if not isinstance(encoded, str):
            raise ResumeEvidenceError("result cursor has no base64 payload")
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise ResumeEvidenceError("result cursor base64 is malformed") from exc
        if _integer(page.get("bytes"), "cursor.bytes") != len(chunk):
            raise ResumeEvidenceError("result cursor byte count is inconsistent")
        next_offset = _integer(page.get("next_offset"), "cursor.next_offset")
        if next_offset != offset + len(chunk) or next_offset > size:
            raise ResumeEvidenceError("result cursor next offset is inconsistent")
        chunks.append(chunk)
        offset = next_offset
        eof = page.get("eof")
        if not isinstance(eof, bool):
            raise ResumeEvidenceError("result cursor EOF flag is malformed")
        if eof:
            if offset != size:
                raise ResumeEvidenceError("result cursor ended before declared size")
            break
        if not chunk:
            raise ResumeEvidenceError("result cursor made no progress")
    payload = b"".join(chunks)
    if len(payload) != size:
        raise ResumeEvidenceError("ResultRef payload failed final size verification")
    if hashlib.sha256(payload).hexdigest() != checked["sha256"]:
        raise ResumeEvidenceError("ResultRef payload checksum differs from its durable hash")
    _validate_inline(checked, payload)
    if budget is not None:
        budget.check_time(f"verifying result evidence {checked['result_id']}")
    return payload


def read_full_json_result(manager: RunManagerReader, run_id: str, ref: dict, *,
                          max_bytes: int = 64 * 1024 * 1024,
                          budget: _EvidenceBudget | None = None) -> dict:
    """Return one complete hash-verified JSON object from a ResultRef."""

    checked = _validate_result_ref(run_id, ref, require_json=True)
    payload = read_full_result_bytes(
        manager, run_id, checked, max_bytes=max_bytes, budget=budget,
    )
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ResumeEvidenceError("ResultRef is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ResumeEvidenceError("resume JSON evidence must be an object")
    return value


def _file_identity(path: Path) -> tuple[int, int, int, int, int]:
    """Return a cacheable identity for one exact filesystem snapshot."""

    metadata = path.stat()
    return (
        int(metadata.st_size),
        int(getattr(metadata, "st_mtime_ns", metadata.st_mtime * 1_000_000_000)),
        int(getattr(metadata, "st_ctime_ns", metadata.st_ctime * 1_000_000_000)),
        int(getattr(metadata, "st_dev", 0)),
        int(getattr(metadata, "st_ino", 0)),
    )


def _file_sha256(path: Path, *, budget: _EvidenceBudget | None = None,
                 phase: str = "hashing outbound evidence") -> str:
    digest = hashlib.sha256()
    if budget is not None:
        budget.check_time(phase)
    with path.open("rb") as stream:
        while True:
            if budget is not None:
                budget.check_time(phase)
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    if budget is not None:
        budget.check_time(phase)
    return digest.hexdigest()


def _strict_outbound_path(raw_value: Any, allowed_roots: tuple[Path, ...]) -> Path:
    raw_text = str(raw_value or "")
    if not raw_text or "\0" in raw_text:
        raise ResumeEvidenceError("checkpoint outbound path is empty")
    raw = Path(raw_text).expanduser()
    if not raw.is_absolute() or ".." in raw.parts:
        raise ResumeEvidenceError("checkpoint outbound path must be absolute and traversal-free")
    if raw.is_symlink():
        raise ResumeEvidenceError("checkpoint outbound path must not be a symlink")
    try:
        lexical = Path(os.path.abspath(raw))
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise ResumeEvidenceError("checkpoint outbound file is missing") from exc
    if lexical != resolved:
        raise ResumeEvidenceError("checkpoint outbound path traverses a symlink")
    if not resolved.is_file():
        raise ResumeEvidenceError("checkpoint outbound path is not a regular file")
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    raise ResumeEvidenceError("checkpoint outbound path is outside allowed roots")


def restore_outbound_descriptors(
    checkpoint: dict,
    *,
    run_id: str,
    allowed_roots: Sequence[str | os.PathLike[str]],
    budget: _EvidenceBudget | None = None,
) -> tuple[OutboundDescriptor, ...]:
    """Verify checkpoint media and return inert descriptors without queue/send effects."""

    raw_items = checkpoint.get("outbound")
    if not isinstance(raw_items, list):
        raise ResumeEvidenceError("checkpoint outbound must be a list")
    if not raw_items:
        return ()
    if not allowed_roots:
        raise ResumeEvidenceError("outbound recovery requires explicit allowed roots")
    roots: list[Path] = []
    for raw_root in allowed_roots:
        try:
            root = Path(raw_root).expanduser().resolve(strict=True)
        except OSError as exc:
            raise ResumeEvidenceError("an allowed outbound root does not exist") from exc
        if not root.is_dir():
            raise ResumeEvidenceError("an allowed outbound root is not a directory")
        roots.append(root)
    restored: list[OutboundDescriptor] = []
    queue_ids: set[str] = set()
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ResumeEvidenceError(f"outbound[{index}] is not an object")
        kind = str(item.get("kind") or "")
        if kind not in _ALLOWED_OUTBOUND_KINDS:
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid kind")
        path = _strict_outbound_path(item.get("path"), tuple(roots))
        mime = str(item.get("mime") or "")
        if not _MIME.fullmatch(mime):
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid MIME type")
        if kind == "photo" and not mime.lower().startswith("image/"):
            raise ResumeEvidenceError("photo descriptor is not image MIME")
        if kind == "audio" and not mime.lower().startswith("audio/"):
            raise ResumeEvidenceError("audio descriptor is not audio MIME")
        size = _integer(item.get("size"), f"outbound[{index}].size")
        digest = str(item.get("sha256") or "")
        if not _SHA256.fullmatch(digest):
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid sha256")
        try:
            identity_before = _file_identity(path)
        except OSError as exc:
            raise ResumeEvidenceError(
                f"outbound[{index}] file metadata changed"
            ) from exc
        if identity_before[0] != size:
            raise ResumeEvidenceError(f"outbound[{index}] file metadata changed")
        cache_key: tuple[object, ...] | None = None
        already_verified = False
        if budget is not None:
            cache_key = budget.reserve_outbound(
                path, size, digest, identity_before,
            )
            already_verified = budget.outbound_is_verified(cache_key)
        if not already_verified:
            try:
                actual_digest = _file_sha256(
                    path, budget=budget,
                    phase=f"hashing outbound evidence {path.name}",
                )
                identity_after = _file_identity(path)
            except OSError as exc:
                raise ResumeEvidenceError(
                    f"outbound[{index}] file metadata changed"
                ) from exc
            if identity_after != identity_before or actual_digest != digest:
                raise ResumeEvidenceError(f"outbound[{index}] file metadata changed")
            if budget is not None:
                assert cache_key is not None
                budget.mark_outbound_verified(cache_key)
        target = item.get("target_chat_id")
        if isinstance(target, bool) or not isinstance(target, (str, int)) or not str(target).strip():
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid target chat")
        scope = str(item.get("scope") or "")
        if scope not in _ALLOWED_OUTBOUND_SCOPES:
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid scope")
        caption = str(item.get("caption") or "")
        if len(caption) > 1024:
            raise ResumeEvidenceError(f"outbound[{index}] caption is too long")
        reply_to = item.get("reply_to_message_id")
        if (reply_to is not None
                and (isinstance(reply_to, bool) or not isinstance(reply_to, (str, int))
                     or not str(reply_to).strip())):
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid reply target")
        voice_note = item.get("voice_note")
        if not isinstance(voice_note, bool) or (voice_note and kind != "audio"):
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid voice_note flag")
        queue_id = str(item.get("queue_id") or "")
        if not _QUEUE_ID.fullmatch(queue_id) or queue_id in queue_ids:
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid/duplicate queue id")
        queue_ids.add(queue_id)
        descriptor_run = str(item.get("run_id") or "")
        if descriptor_run != run_id:
            raise ResumeEvidenceError(f"outbound[{index}] belongs to another run")
        guard_note = item.get("guard_note", "")
        if not isinstance(guard_note, str) or len(guard_note) > 64 * 1024:
            raise ResumeEvidenceError(f"outbound[{index}] has an invalid guard note")
        restored.append(OutboundDescriptor(
            kind=kind, path=str(path), mime=mime, size=size,
            target_chat_id=target, scope=scope, caption=caption,
            reply_to_message_id=reply_to, voice_note=voice_note,
            queue_id=queue_id, run_id=descriptor_run, sha256=digest,
            guard_note=guard_note,
        ))
    return tuple(restored)


def _validate_events(run_id: str, events: list[dict], manifest: dict, *,
                     budget: _EvidenceBudget | None = None) -> None:
    if not events:
        raise ResumeEvidenceError("run has no event stream")
    reduced_status = "pending"
    model_state: dict[str, dict[str, int]] = {}
    result_owners: dict[int, str] = {}
    for expected_seq, row in enumerate(events, 1):
        if budget is not None and expected_seq % 512 == 1:
            budget.check_time("validating event evidence")
        if not isinstance(row, dict) or row.get("schema") != EVENT_SCHEMA:
            raise ResumeEvidenceError(f"event {expected_seq} has an invalid schema")
        if row.get("run_id") != run_id:
            raise ResumeEvidenceError(f"event {expected_seq} crossed run boundary")
        seq = _integer(row.get("seq"), f"event[{expected_seq}].seq", minimum=1)
        if seq != expected_seq or row.get("id") != f"{run_id}:evt:{seq:08d}":
            raise ResumeEvidenceError("event sequence/id is not contiguous")
        if not str(row.get("at") or ""):
            raise ResumeEvidenceError(f"event {seq} has no timestamp")
        kind = str(row.get("kind") or "")
        if expected_seq == 1 and kind != "run_created":
            raise ResumeEvidenceError("first event is not run_created")
        if kind == "status_changed":
            before = str(row.get("from_status") or "")
            after = str(row.get("to_status") or "")
            if before != reduced_status or after not in _KNOWN_STATUSES:
                raise ResumeEvidenceError("status event ordering is inconsistent")
            reduced_status = after
        call_id = str(row.get("call_id") or "")
        if kind in {
                "model_input", "model_started", "model_input_fallback",
                "model_output", "model_completed"}:
            if not call_id:
                raise ResumeEvidenceError(f"{kind} has no call_id")
            state = model_state.setdefault(call_id, {})
            if kind in state:
                raise ResumeEvidenceError(f"duplicate {kind} for {call_id}")
            if kind == "model_started" and "model_input" not in state:
                raise ResumeEvidenceError("model_started precedes model_input")
            if kind == "model_input_fallback":
                if "model_input" not in state or "model_started" not in state:
                    raise ResumeEvidenceError(
                        "model_input_fallback precedes model_input/model_started"
                    )
                if "model_output" in state:
                    raise ResumeEvidenceError(
                        "model_input_fallback follows model_output"
                    )
            if kind == "model_output" and "model_started" not in state:
                raise ResumeEvidenceError("model_output precedes model_started")
            if kind == "model_completed" and "model_output" not in state:
                raise ResumeEvidenceError("model_completed precedes model_output")
            state[kind] = seq
        if "result" in row:
            ref = _validate_result_ref(run_id, row.get("result"))
            if "call_id" in ref and ref["call_id"] != call_id:
                raise ResumeEvidenceError("ResultRef call_id differs from WAL receipt")
            # A v1 legacy ref has no embedded call id. A repeated physical
            # result identity is nevertheless never a second tool receipt.
            result_number = int(ref["result_id"][len("result-"):])
            if result_number in result_owners and (
                    result_owners[result_number] == "tool_result" or kind == "tool_result"):
                raise ResumeEvidenceError("ResultRef is reused across WAL receipts")
            result_owners[result_number] = kind
    if _integer(manifest.get("event_seq"), "manifest.event_seq") != len(events):
        raise ResumeEvidenceError("manifest event cursor differs from WAL")
    if str(manifest.get("status") or "") != reduced_status:
        raise ResumeEvidenceError("manifest status differs from WAL reduction")


def _validate_snapshot(run_id: str, manifest: dict, summary: dict,
                       context: RunContext, events: list[dict],
                       outstanding: dict[str, dict], *,
                       budget: _EvidenceBudget | None = None) -> None:
    if str((manifest.get("context") or {}).get("run_id") or "") != run_id:
        raise ResumeEvidenceError("manifest context belongs to another run")
    if context.run_id != run_id:
        raise ResumeEvidenceError("public RunContext belongs to another run")
    status = str(manifest.get("status") or "")
    if context.status != status:
        raise ResumeEvidenceError("RunContext status differs from manifest")
    if summary.get("schema") != STATUS_SCHEMA or summary.get("run_id") != run_id:
        raise ResumeEvidenceError("public status view is malformed")
    if summary.get("status") != status:
        raise ResumeEvidenceError("public status differs from manifest")
    if dict(summary.get("requested_control") or {}) != dict(manifest.get("control") or {}):
        raise ResumeEvidenceError("control view differs from manifest")
    if sorted(outstanding) != sorted(summary.get("outstanding_call_ids") or ()):
        raise ResumeEvidenceError("outstanding tool views disagree")
    if summary.get("unknown_result_call_ids") or summary.get("conflicting_start_call_ids"):
        raise ResumeEvidenceError("tool receipt ledger is inconsistent")
    _validate_events(run_id, events, manifest, budget=budget)


def _event_result_json(manager: RunManagerReader, run_id: str, row: dict, *,
                       expected_name: str, max_result_bytes: int,
                       budget: _EvidenceBudget | None = None) -> dict:
    if row.get("name") != expected_name:
        raise ResumeEvidenceError(f"{row.get('kind')} has an unexpected result name")
    return read_full_json_result(
        manager, run_id, row.get("result"), max_bytes=max_result_bytes,
        budget=budget,
    )


def _validate_model_input(value: dict) -> dict:
    if not isinstance(value.get("messages"), list) or not isinstance(value.get("tools"), list):
        raise ResumeEvidenceError("model input lacks exact messages/tools lists")
    if "system" not in value:
        raise ResumeEvidenceError("model input lacks its exact system value")
    _saved_pointer_catalog(value)
    return copy.deepcopy(value)


def _offered_tool_names(model_input: dict) -> frozenset[str]:
    try:
        return tool_offerings.local_function_names(model_input.get("tools") or ())
    except tool_offerings.ToolOfferingError as exc:
        raise ResumeEvidenceError(str(exc)) from exc


def _validate_model_output(value: dict) -> dict:
    if not isinstance(value.get("text"), str):
        raise ResumeEvidenceError("model output text is malformed")
    if not isinstance(value.get("blocks"), list):
        raise ResumeEvidenceError("model output blocks are malformed")
    if not isinstance(value.get("stop_reason"), str):
        raise ResumeEvidenceError("model output stop_reason is malformed")
    return copy.deepcopy(value)


def _run_has_no_addressee_context(context: RunContext | None) -> bool:
    """True only for self-authored work classes born without any delivery address."""
    return bool(
        context is not None
        and context.kind in work_loop.WORK_KINDS
        and context.principal_id == "praxis:self"
        and context.origin_chat_id is None
        and context.delivery_chat_id is None
        and not context.origin_message_ids
    )


def is_hourly_self_run(context: RunContext | None) -> bool:
    # The pulse ledger binding is checked at dispatch and again at projection.
    return (context is not None and context.kind == "task_window"
            and context.scope == "owner" and bool(context.hourly_pulse_id)
            and _run_has_no_addressee_context(context))


def is_case_return(context: RunContext | None) -> bool:
    """Classify the private window, not its authority or the outcome of its case.

    Continuity verifies the actual reservation/decision and local owner on resume.
    These windows share the hourly batch proof, never pulse or alarm state.
    """
    import work_cases
    return (context is not None and context.kind == 'task_window' and context.scope == 'owner'
            and _run_has_no_addressee_context(context) and not context.hourly_pulse_id
            and not context.forge_task_id and not context.work_alarm_id
            and work_cases.private_return(context.work_id) and context.goal == 'case:' + context.work_id)


_HOURLY_CLOSING_TOOLS = frozenset({"end_turn", "task_control"})
_HOURLY_BRIDGE_TOOLS = frozenset({"python", "run_command", "shell", "coding_run"})


def hourly_wrapped_closing_intent(name: str, raw_input: dict) -> tuple[str, dict] | None:
    """Decode evidence, not dispatch authority. Callers must require a completed hand."""
    if name != "call":
        return None
    target = raw_input.get("name")
    if not isinstance(target, str) or target.strip() not in _HOURLY_CLOSING_TOOLS:
        return None
    try:
        args = tool_offerings.parse_call_args(raw_input.get("args_json"))
    except (ValueError, RecursionError):
        raise ResumeEvidenceError("wrapped hourly closing intent has malformed arguments") from None
    return target.strip(), {key: value for key, value in args.items() if value is not None}


def accepted_closing_word(name: str, args: dict, metadata: object) -> dict[str, str] | None:
    """Read a hand's machine acceptance, not the result prose or the request alone.

    The caller must already have matched the tool intent and result to the exact
    offered call in this run. `target` is the normalized action the hand accepted.
    """
    if (name not in ("end_turn", "task_control") or not isinstance(metadata, dict)
            or metadata.get("schema") != TOOL_RESULT_METADATA_SCHEMA
            or metadata.get("outcome") != "ok"):
        return None
    key = "outcome" if name == "end_turn" else "action"
    action = str(args.get(key) or "").strip().lower()
    if action not in work_loop.CLOSING_ACTIONS or metadata.get("target") != action:
        return None
    fields = ("note",) if name == "end_turn" else ("summary", "evidence", "blocker", "wake_on")
    word = {"action": action}
    for key in fields:
        text = str(args.get(key) or "").strip()
        if text:
            word[key] = text
    if name == "end_turn" and action != "done" and not word.get("note"):
        return None
    return word


def _inert_closing_refusal(metadata: object) -> bool:
    # A closing hand may read its work card before refusing; writes, opaque
    # operations, truncated audit, targets, images and outbound are not inert.
    if (not isinstance(metadata, dict) or metadata.get("schema") != TOOL_RESULT_METADATA_SCHEMA
            or metadata.get("outcome") != "refused" or metadata.get("outbound") != []
            or not metadata.keys() <= {"schema", "outcome", "outbound", "operations"}):
        return False
    operations = metadata.get("operations", [])
    return isinstance(operations, list) and all(
        isinstance(op, list) and len(op) == 2 and op[0] == "read" and isinstance(op[1], str)
        for op in operations
    )


def hourly_closing_slots(words: Sequence[tuple[str, dict[str, str]]]) -> dict[str, Any]:
    """Apply acceptances in receipt order, retaining the two independent slots."""
    slots = {"control": None, "finished": False, "finish_note": ""}
    for name, word in words:
        if name == "task_control":
            slots["control"] = word
        elif name == "end_turn":
            slots["finished"] = True
            note = word.get("note")
            slots["finish_note"] = word["action"] + (f": {note}" if note else "")
    return slots


def _checkpoint_end_turn(checkpoint: dict) -> bool:
    state = checkpoint.get("work_loop")
    if (not isinstance(state, dict) or state.get("schema") != "praxis.work-loop-state.v1"
            or state.get("finished") is not True or not isinstance(state.get("finish_note"), str)):
        return False
    action, _, note = state["finish_note"].partition(": ")
    return action in work_loop.CLOSING_ACTIONS and bool(action == "done" or note.strip())


def _checkpoint_control(checkpoint: dict | None) -> dict | None:
    """Return one validated work-loop closing word from an exact checkpoint.

    This deliberately accepts only the existing checkpoint schema and only the three
    actions the live loop can persist.  The caller still owns the run-kind, lease,
    outstanding-tool and outbound boundaries.
    """
    state = checkpoint.get("work_loop") if isinstance(checkpoint, dict) else None
    if not isinstance(state, dict) or state.get("schema") != "praxis.work-loop-state.v1":
        return None
    control = state.get("control")
    if not isinstance(control, dict) or control.get("action") not in work_loop.CLOSING_ACTIONS:
        return None
    clean = {"action": str(control["action"])}
    for key in ("summary", "evidence", "blocker", "wake_on"):
        value = control.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise ResumeEvidenceError("checkpoint work control has a non-text field")
            text = value.strip()
            if text:
                clean[key] = text
    return clean


def _checkpoint_value(manager: RunManagerReader, run_id: str, row: dict, *,
                      max_result_bytes: int,
                      budget: _EvidenceBudget | None = None) -> dict:
    value = _event_result_json(
        manager, run_id, row, expected_name="tool-loop-checkpoint",
        max_result_bytes=max_result_bytes, budget=budget,
    )
    validate_checkpoint(value)
    return copy.deepcopy(value)


def validate_checkpoint(value: dict) -> None:
    schema = value.get("schema")
    if schema not in (CHECKPOINT_SCHEMA, CHECKPOINT_SCHEMA_V2):
        raise ResumeEvidenceError("tool-loop checkpoint has an invalid schema")
    # Number of completed model iterations: initial input can checkpoint at zero.
    _integer(value.get("iteration"), "checkpoint.iteration", minimum=0)
    if "system" not in value or not isinstance(value.get("messages"), list):
        raise ResumeEvidenceError("checkpoint lacks exact system/messages")
    if not isinstance(value.get("tools"), list) or not isinstance(value.get("outbound"), list):
        raise ResumeEvidenceError("checkpoint lacks exact tools/outbound lists")
    if schema == CHECKPOINT_SCHEMA_V2 and "tool_profile" not in value:
        raise ResumeEvidenceError("v2 checkpoint lacks its saved tool profile")
    if schema == CHECKPOINT_SCHEMA and ("tool_profile" in value or "catalog" in value):
        raise ResumeEvidenceError("v1 checkpoint contains v2 tool profile fields")
    _saved_pointer_catalog(value)


def _result_outbound_descriptors(
    row: dict,
    *,
    run_id: str,
    allowed_roots: Sequence[str | os.PathLike[str]],
    budget: _EvidenceBudget | None = None,
) -> tuple[OutboundDescriptor, ...]:
    metadata = row.get("metadata")
    if metadata is None:
        return ()
    if (not isinstance(metadata, dict)
            or metadata.get("schema") != TOOL_RESULT_METADATA_SCHEMA
            or not isinstance(metadata.get("outbound"), list)):
        raise ResumeEvidenceError("tool_result carries malformed durability metadata")
    return restore_outbound_descriptors(
        {"outbound": copy.deepcopy(metadata["outbound"])},
        run_id=run_id, allowed_roots=allowed_roots, budget=budget,
    )


def _same_descriptor(left: OutboundDescriptor, right: OutboundDescriptor) -> bool:
    return left.as_dict() == right.as_dict()


def _merge_result_outbound(
    checkpoint_outbound: tuple[OutboundDescriptor, ...],
    result_outbound: tuple[OutboundDescriptor, ...],
    *,
    checkpoint_includes_results: bool,
) -> tuple[OutboundDescriptor, ...]:
    by_id = {item.queue_id: item for item in checkpoint_outbound}
    if len(by_id) != len(checkpoint_outbound):
        raise ResumeEvidenceError("checkpoint has duplicate outbound queue ids")
    if checkpoint_includes_results:
        for item in result_outbound:
            existing = by_id.get(item.queue_id)
            if existing is None or not _same_descriptor(existing, item):
                raise ResumeEvidenceError(
                    "post-tool checkpoint omitted or changed atomic tool outbound")
        return checkpoint_outbound
    merged = list(checkpoint_outbound)
    for item in result_outbound:
        if item.queue_id in by_id:
            raise ResumeEvidenceError(
                "uncheckpointed tool outbound duplicates an older queue id")
        by_id[item.queue_id] = item
        merged.append(item)
    return tuple(merged)


def _guarded_media_ids(
    manager: RunManagerReader,
    run_id: str,
    events: list[dict],
    *,
    output_row: dict,
    model_output: dict,
    scope: str,
    max_result_bytes: int,
    budget: _EvidenceBudget | None = None,
) -> tuple[str, ...] | None:
    draft = str(model_output.get("text") or "")
    draft_sha = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    input_rows = [row for row in events if row.get("kind") == "outbound_guard_input"]
    all_receipt_rows = [row for row in events if row.get("kind") == "outbound_guard_result"]
    current_call_id = f"{OUTBOUND_GUARD_CALL_PREFIX}:{run_id}"
    legacy_call_id = f"{LEGACY_OUTBOUND_GUARD_CALL_PREFIX}:{run_id}"
    receipt_rows = [row for row in all_receipt_rows if row.get("call_id") == current_call_id]
    legacy_receipt_rows = [row for row in all_receipt_rows
                           if row.get("call_id") == legacy_call_id]
    unknown_receipts = [row for row in all_receipt_rows
                        if row.get("call_id") not in {current_call_id, legacy_call_id}]
    if unknown_receipts:
        raise ResumeEvidenceError("outbound guard receipt has invalid identity")
    if (len(input_rows) > 1 or len(receipt_rows) > 1
            or (scope == "group" and len(legacy_receipt_rows) > 1)):
        raise ResumeEvidenceError("outbound guard evidence is duplicated")

    input_ids: tuple[str, ...] | None = None
    if input_rows:
        row = input_rows[0]
        if (int(row.get("seq") or 0) <= int(output_row["seq"])
                or row.get("call_id") != f"outbound-guard-input:{run_id}"):
            raise ResumeEvidenceError("outbound guard input has invalid ordering/identity")
        value = _event_result_json(
            manager, run_id, row, expected_name="outbound-guard-input",
            max_result_bytes=max_result_bytes, budget=budget,
        )
        ids = value.get("media_queue_ids")
        if (value.get("schema") != OUTBOUND_GUARD_INPUT_SCHEMA
                or value.get("draft_sha256") != draft_sha
                or not isinstance(ids, list)
                or any(not isinstance(item, str) or not _QUEUE_ID.fullmatch(item)
                       for item in ids)
                or len(ids) != len(set(ids))):
            raise ResumeEvidenceError("outbound guard input is malformed")
        input_ids = tuple(ids)

    receipt_ids: tuple[str, ...] | None = None
    selected_receipts = receipt_rows or (legacy_receipt_rows if scope == "group" else [])
    if selected_receipts:
        row = selected_receipts[0]
        selected_legacy = row.get("call_id") == legacy_call_id
        expected_call_id = legacy_call_id if selected_legacy else current_call_id
        expected_schemas = ({LEGACY_OUTBOUND_GUARD_SCHEMA} if selected_legacy else {
            OUTBOUND_GUARD_SCHEMA, PREVIOUS_OUTBOUND_GUARD_SCHEMA,
        })
        if (int(row.get("seq") or 0) <= int(output_row["seq"])
                or (input_rows and int(row["seq"]) <= int(input_rows[0]["seq"]))
                or row.get("call_id") != expected_call_id):
            raise ResumeEvidenceError("outbound guard receipt has invalid ordering/identity")
        value = _event_result_json(
            manager, run_id, row, expected_name="outbound-guard",
            max_result_bytes=max_result_bytes, budget=budget,
        )
        ids = value.get("media_queue_ids")
        decision_fields_ok = (selected_legacy
                              or value.get("schema") == PREVIOUS_OUTBOUND_GUARD_SCHEMA
                              or all(
                                  isinstance(value.get(field), str)
                                  for field in ("advisor", "advisor_verdict", "advisor_reason",
                                                "praxis_decision")
                              ))
        if (value.get("schema") not in expected_schemas
                or value.get("draft_sha256") != draft_sha
                or not isinstance(value.get("text"), str)
                or not decision_fields_ok
                or not isinstance(ids, list)
                or any(not isinstance(item, str) or not _QUEUE_ID.fullmatch(item)
                       for item in ids)
                or len(ids) != len(set(ids))):
            raise ResumeEvidenceError("outbound guard receipt is malformed")
        receipt_ids = tuple(ids)
    if input_ids is not None and receipt_ids is not None and input_ids != receipt_ids:
        raise ResumeEvidenceError("outbound guard input/result media sets differ")
    return receipt_ids if receipt_ids is not None else input_ids


def _utc_now_iso() -> str:
    """Сейчас в том же виде, в каком `work_loop` записывает срок. Одна форма на обе стороны:
    сравнение строк работает только пока формат один, и это не совпадение, а решение."""
    return work_loop.iso_utc(time.time())


def _checkpoint_after_her_word(checkpoint: dict, wake: dict | None = None,
                               parked_at: str = "", *, hourly: bool = False) -> dict:
    """Ход, отданный исполнителю, начинается БЕЗ её уже исполненного слова.

    `work_loop.restore()` поднимает из точки продолжения и прогресс, и её управление ЭТИМ
    ходом. Для обрыва процесса это верно: слово ещё не сработало. Для «жду» — наоборот:
    слово сработало, прогон был припаркован и вот разбужен. Оставить его значит закрыть
    возобновлённый ход тем же словом на первом же тексте, не сделав ничего, — и так каждый
    час, вечно. Это была бы пятая петля возобновления в этом доме, просто медленная.

    Бюджет продолжений тоже с нуля: он про ОДИН ход, а это уже следующий.

    Сужение точки продолжения перед передачей исполнителю — не новость: рядом ровно этим
    занят `_checkpoint_for_media_ids`.
    """
    state = checkpoint.get("work_loop")
    if not isinstance(state, dict):
        return checkpoint
    woken = {"wake_on": str((wake or {}).get("wake_on") or ""),
             "not_before": str((wake or {}).get("not_before") or ""),
             "parked_at": str(parked_at or "")}
    state = {**state, "control": None, "used": 0, "woken": woken}
    if hourly:
        # task_control won if both closing hands were called in this batch.
        state.update(finished=False, finish_note="")
    return {**checkpoint, "work_loop": state}


def _inbox_error(cause: str) -> ResumeEvidenceError:
    return ResumeEvidenceError(frame_language.text("helper.run_resume.inbox_rejected", cause=cause))


_INBOX_EFFECT_EVENTS = TOOL_OUTCOME_KINDS | {
    "tool_started", "hand_requested", "outbound_guard_input", "outbound_guard_result",
}


def _text_only(content: object) -> bool:
    return isinstance(content, str) or (
        isinstance(content, list) and bool(content) and all(
            isinstance(block, dict) and set(block) == {"type", "text"}
            and block["type"] == "text" and isinstance(block["text"], str)
            for block in content))


def _with_interrupted_inbox(checkpoint: dict, model_input: dict) -> dict:
    """Recover only appended chat text, never the provider projection or its state.

    A plain user message marks inbox traffic. Structured wake notes alone
    have a separate replay path. A note or an assistant response can also
    follow a new address before the interrupted request.
    """
    if any(row.get("signed_thinking_omitted") is True for row in (checkpoint, model_input)):
        raise _inbox_error("signed_thinking_omitted")
    tape = model_input.get("keat_economy_legacy_messages", model_input["messages"])
    if 'forks_members' in model_input:
        checkpoint = dict(checkpoint, forks_members=model_input['forks_members'])
    if isinstance(tape, list) and model_input.get('forks_frame') != checkpoint.get('forks_frame'):
        # A refreshed group cut cannot be spliced onto yesterday's prefix.
        return checkpoint
    original = checkpoint["messages"]
    if not isinstance(tape, list) or tape[:len(original)] != original:
        raise _inbox_error("history_prefix")
    extra = tape[len(original):]
    if any(not isinstance(row, dict) or set(row) != {"role", "content"}
           or row["role"] not in ("user", "assistant") or not _text_only(row["content"])
           for row in extra):
        raise _inbox_error("non_text_history")
    if not any(row["role"] == "user" and isinstance(row["content"], str) for row in extra):
        return checkpoint
    return dict(checkpoint, messages=original + copy.deepcopy(extra))


def _owner_followup_checkpoint(checkpoint: dict, previous: dict | None,
                               model_input: dict, model_output: dict) -> bool:
    """The desktop drain checkpoints a late batch *before* ACK and next input.

    A bare end_turn can then be the last model event. Unlike a work-loop
    note this boundary spends no continuation and clears only closure.
    Require the exact prior answer and plain new user rows, no new routes.
    """
    if not previous or model_output.get("stop_reason") != "end_turn":
        return False
    tape = model_input.get("keat_economy_legacy_messages", model_input["messages"])
    state = previous.get("work_loop")
    if (not isinstance(state, dict) or state.get("schema") != "praxis.work-loop-state.v1"
            or checkpoint.get("work_loop") != dict(state, control=None, finished=False, finish_note="")
            or checkpoint["iteration"] != previous["iteration"] + 1
            or any(row.get("signed_thinking_omitted") for row in (previous, model_input, model_output, checkpoint))
            or any(checkpoint.get(k) != previous.get(k) for k in (
                "schema", "tools", "tool_catalog", "catalog", "tool_profile", "system", "outbound"))
            or model_input["tools"] != previous["tools"] or tape != previous["messages"]
            or model_input.get("frame_v6_live_system", model_input["system"]) != previous["system"]):
        return False
    blocks = model_output["blocks"] or [{"type": "text", "text": model_output["text"]}]
    assistant = {"role": "assistant", "content": blocks}
    if "provider_continuation" in model_output:
        assistant["provider_continuation"] = model_output["provider_continuation"]
    messages = checkpoint["messages"]
    batch = messages[len(tape) + 1:]
    return (bool(batch) and _text_only(blocks) and messages[:len(tape) + 1] == tape + [assistant]
            and all(isinstance(row, dict) and set(row) == {"role", "content"}
                    and row["role"] == "user" and isinstance(row["content"], str)
                    for row in batch))


def _checkpoint_for_media_ids(checkpoint: dict, queue_ids: Sequence[str]) -> dict:
    wanted = list(queue_ids)
    wanted_set = set(wanted)
    filtered = [
        item for item in checkpoint.get("outbound") or ()
        if isinstance(item, dict) and str(item.get("queue_id") or "") in wanted_set
    ]
    if [str(item.get("queue_id") or "") for item in filtered] != wanted:
        raise ResumeEvidenceError("durable media ids differ from checkpoint order/content")
    return {**checkpoint, "outbound": filtered}


def _permanently_refused_media(events: list[dict]) -> frozenset[str]:
    """Queue ids whose upload the route refused FOREVER (terminal outcome).

    ``telegram_media_permanently_refused`` closes the ``delivery-media:*`` tool
    call without a ``telegram-media`` receipt: the refusal IS the outcome.  Until
    this reduction existed, a refused upload stayed "pending" in planning even
    though its staged file was legitimately deleted — the run could then never
    plan past ``checkpoint outbound file is missing`` and stayed blocked forever
    (live zombies run-20260803…-d4d702ad / run-20260805…-53888fee).
    """
    refused: set[str] = set()
    for row in events:
        if row.get("kind") != "telegram_media_permanently_refused":
            continue
        call_id = str(row.get("call_id") or "")
        queue_id = call_id.removeprefix("delivery-media:")
        if not _QUEUE_ID.fullmatch(queue_id) or call_id != f"delivery-media:{queue_id}":
            raise ResumeEvidenceError("permanent media refusal has an invalid call_id")
        if queue_id in refused:
            raise ResumeEvidenceError("permanent media refusal is duplicated")
        refused.add(queue_id)
    return frozenset(refused)


def _completed_transport_media(
    manager: RunManagerReader,
    run_id: str,
    events: list[dict],
    *,
    max_result_bytes: int,
    budget: _EvidenceBudget | None = None,
) -> frozenset[str]:
    completed: set[str] = set()
    for index, row in enumerate(events, 1):
        if budget is not None and index % 512 == 1:
            budget.check_time("reconstructing Telegram media receipts")
        if row.get("kind") != "tool_result" or row.get("name") != "telegram-media":
            continue
        call_id = str(row.get("call_id") or "")
        if not call_id.startswith("delivery-media:"):
            raise ResumeEvidenceError("Telegram media receipt has an invalid call_id")
        value = _event_result_json(
            manager, run_id, row, expected_name="telegram-media",
            max_result_bytes=max_result_bytes, budget=budget,
        )
        queue_id = str(value.get("queue_id") or "")
        if (not _QUEUE_ID.fullmatch(queue_id)
                or call_id != f"delivery-media:{queue_id}"
                or value.get("ok") is not True):
            raise ResumeEvidenceError("Telegram media receipt is malformed")
        if queue_id in completed:
            raise ResumeEvidenceError("Telegram media receipt is duplicated")
        completed.add(queue_id)
    return frozenset(completed)


def _latest_status_change(events: list[dict], status: str) -> dict | None:
    for row in reversed(events):
        if row.get("kind") == "status_changed" and row.get("to_status") == status:
            return row
    return None


def _pause_kind(row: dict | None) -> str:
    """Машинный вид паузы из события перехода. Пусто — событие старше протокола."""
    details = (row or {}).get("details")
    if not isinstance(details, dict):
        return ""
    return str(details.get(work_loop.PAUSE_KIND_KEY) or "")


def _her_word_wait(row: dict | None) -> dict | None:
    """Её «жду» → условие возврата, или None, если пауза не её.

    Читается ЗАПИСЬ, а не проза: `details.task_control.action == "wait"`. Поле `wake`
    может отсутствовать у прогонов, припаркованных до 12.08 — тогда пола нет и работа
    поднимается на ближайшем проходе. Это осознанно: у них уже отнят день, добавлять им
    ещё час ожидания не за что.
    """
    details = (row or {}).get("details")
    if not isinstance(details, dict):
        return None
    control = details.get("task_control")
    said_wait = isinstance(control, dict) and str(control.get("action") or "") == "wait"
    if _pause_kind(row) != work_loop.PAUSE_HER_WAIT and not said_wait:
        return None
    if row.get("control_action") or row.get("requested_by"):
        # Пауза, поставленная пультом ПОВЕРХ её слова, остаётся владельческой: автомат её
        # не поднимает. Иначе «останови» от владельца снималось бы её же прошлым «жду».
        return None
    wake = details.get("wake")
    return dict(wake) if isinstance(wake, dict) else {}


def _road_wait(row: dict | None) -> dict | None:
    details = (row or {}).get("details")
    if not isinstance(details, dict) or _pause_kind(row) != work_loop.PAUSE_ROAD_WAIT:
        return None
    if row.get("control_action") or row.get("requested_by"):
        return None
    wait = details.get("road_wait")
    return dict(wait) if isinstance(wait, dict) else None


def _landed_wait(events: list[dict], checkpoint_seq: int) -> dict | None:
    """A process recovery pause can follow an already consumed authored wait."""
    for row in reversed(events):
        if row["seq"] <= checkpoint_seq:
            break
        if (row["kind"] == "status_changed" and row.get("to_status") == "paused"
                and _her_word_wait(row) is not None):
            return row
    return None


def text_is_a_note(context: RunContext | None, tools: Any) -> bool:
    """Терминальный текст хода с ЭТИМ набором рук — заметка себе, а не сообщение?

    Один вопрос и один ответчик на обе стороны шва. Планировщик спрашивает про точный
    вход модели, уже лежащий в durable; исполнитель — про тот набор, с которым он сам
    только что докрутил цикл. Набор в обоих случаях один и тот же объект, и разъехаться
    двум ответам не на чем. Разбор, почему спрашивается набор рук, а не живой рычаг, —
    в `_authored_under_reply_hand` ниже.
    """
    if str(getattr(context, "kind", "") or "") not in work_loop.NOTE_KINDS:
        return False
    if not isinstance(tools, (list, tuple)):
        return False
    # `type` в дескрипторе — это hosted-рука провайдера (веб-поиск); локальной руки с
    # таким полем не бывает, и присвоить себе чужое имя она не должна.
    return any(isinstance(item, dict) and "type" not in item
               and item.get("name") == REPLY_HAND
               for item in tools)


def _authored_under_reply_hand(context: RunContext | None, model_input: dict) -> bool:
    """Рождён ли ЭТОТ ход контрактом руки ответа. -> True, если его текст — заметка.

    ⚠ СПРАШИВАЕТСЯ РАСПИСКА ХОДА, А НЕ ЖИВОЙ РЫЧАГ, И ЭТО НЕ ПРИДИРКА.
    Рычаг `PRAXIS_CHAT_REPLY_HAND` отвечает на вопрос «каким контрактом рождать НОВЫЕ
    ходы». Здесь вопрос другой: «каким контрактом был рождён ход, который уже лежит в
    durable?» Живой рычаг — свидетель не того слоя, и оба его ответа были бы неправдой:

      * подняли рычаг, а на диске лежит вчерашний ход старого контракта — его
        терминальный текст ВПРАВДУ был сообщением, и превратить его в заметку значит
        потерять уже сказанное человеку;
      * опустили рычаг обратно, а на диске лежит ход нового контракта — его текст
        заметкой и остался, и доставить её значит сказать то, чего я не говорила.

    Точный вход модели знает это сам: рука `reply` попадает в предложенный набор ровно
    тогда, когда ход идёт по новому контракту (`agent.offered_tools_for` вырезает её при
    опущенном рычаге), и этот набор записан вместе с ходом. Пока рычаг опущен, ни один
    чат-ход рукой не располагает — значит признак не срабатывает нигде, и поведение
    остаётся прежним байт-в-байт.

    Функция намеренно ТОТАЛЬНА: она ничего не бросает. Кривой список рук — забота
    `_offered_tool_names` в ветке инструментов; заводить из-за него новый способ
    забраковать терминальный ход, который вчера планировался спокойно, нельзя.
    """
    tools = model_input.get("tools") if isinstance(model_input, dict) else None
    return text_is_a_note(context, tools)


def _continued_note_checkpoint(checkpoint: dict, previous: dict | None,
                               model_input: dict, model_output: dict) -> bool:
    """Bind a post-text checkpoint to this exact new continuation, not an old tape."""
    try:
        state = checkpoint.get("work_loop") or {}
        previous_state = (previous or {}).get("work_loop") or {}
        used = state.get("used")
        if (type(used) is not int or used != int(previous_state.get("used") or 0) + 1
                or checkpoint["iteration"] <= int((previous or {}).get("iteration") or 0)):
            return False
        # Compare the canonical tape rather than a provider-only KEAT projection.
        # Identical assistant texts can legitimately occur on consecutive calls.
        tape = model_input.get("keat_economy_legacy_messages", model_input["messages"])
        messages = checkpoint.get("messages")
        if (not isinstance(messages, list) or not isinstance(tape, list)
                or len(messages) != len(tape) + 2 or messages[:-2] != tape
                or checkpoint["tools"] != model_input["tools"]
                or checkpoint["system"] != model_input.get("frame_v6_live_system", model_input["system"])):
            return False
        assistant, user = messages[-2], messages[-1]
        if (not isinstance(assistant, dict) or assistant.get("role") != "assistant"
                or not isinstance(user, dict) or user.get("role") != "user"):
            return False
        note = user.get("content")
        if (not isinstance(note, list) or not note
                or any(not isinstance(block, dict) or block.get("type") != "text"
                       or not isinstance(block.get("text"), str) for block in note)
                or not note[0]["text"].strip()):
            return False
        blocks = [block for block in model_output.get("blocks") or ()
                  if isinstance(block, dict) and block.get("type") == "text"]
        expected = blocks or [{"type": "text", "text": str(model_output.get("text") or "")}]
        return assistant.get("content") == expected
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _is_recovery_pause(events: list[dict], status: str, control: dict) -> bool:
    if status != "paused" or control:
        return False
    row = _latest_status_change(events, "paused")
    reason = str((row or {}).get("reason") or "")
    recovered = bool(
        row
        and not row.get("control_action")
        and not row.get("requested_by")
        and (_pause_kind(row) == work_loop.PAUSE_PROCESS_RECOVERY
             or reason in _RECOVERY_PAUSE_REASONS
             or _DIRECT_OUTBOX_PAUSE.fullmatch(reason))
    )
    if recovered:
        return True
    # A human pause is resumable only after a later, durable owner
    # authorization cleared the control request.  The executor still has to
    # acquire the ordinary revision/event cursor lease before any effects.
    if not row:
        return False
    authorization = next(
        (item for item in reversed(events)
         if item.get("kind") in {"resume_authorized", "resume_stale_reopened"}),
        None,
    )
    return bool(
        authorization
        and int(authorization.get("seq") or 0) > int(row.get("seq") or 0)
        and str(authorization.get("requested_by") or "").strip()
    )


def _transport_intent(run_id: str, context: RunContext, events: list[dict]) -> dict | None:
    found = [row for row in events
             if row.get("kind") == "tool_started" and row.get("tool") == "telegram.deliver"]
    if not found:
        return None
    if len(found) != 1:
        raise ResumeEvidenceError("run has multiple Telegram delivery intents")
    row = found[0]
    if row.get("call_id") != f"delivery:{run_id}":
        raise ResumeEvidenceError("Telegram delivery intent has an invalid call_id")
    if row.get("side_effect") is not True or row.get("idempotent") is not True:
        raise ResumeEvidenceError("Telegram delivery intent is not marked idempotent")
    if row.get("idempotency_key") != f"telegram-delivery:{run_id}":
        raise ResumeEvidenceError("Telegram delivery intent has an invalid idempotency key")
    args = row.get("args")
    route = str(args.get("chat_id") or "").strip() if isinstance(args, dict) else ""
    if not isinstance(args, dict) or not route or route.lower() in {"none", "null"}:
        raise ResumeEvidenceError("Telegram delivery intent has no exact route")
    if context.delivery_chat_id is not None and str(args["chat_id"]) != context.delivery_chat_id:
        raise ResumeEvidenceError("Telegram delivery route differs from RunContext")
    for later in events[int(row["seq"]):]:
        if later.get("kind") in {
                "model_input", "model_started", "model_input_fallback",
                "model_output", "run_checkpoint"}:
            raise ResumeEvidenceError("model authoring continued after Telegram delivery intent")
    return copy.deepcopy(row)


def _model_pair(manager: RunManagerReader, run_id: str, output_row: dict,
                events: list[dict], *, max_result_bytes: int,
                budget: _EvidenceBudget | None = None) -> tuple[dict, dict]:
    call_id = str(output_row.get("call_id") or "")
    inputs = [row for row in events
              if row.get("kind") == "model_input" and row.get("call_id") == call_id]
    if len(inputs) != 1 or int(inputs[0]["seq"]) >= int(output_row["seq"]):
        raise ResumeEvidenceError("model output has no unique earlier model input")
    fallbacks = [row for row in events
                 if (row.get("kind") == "model_input_fallback"
                     and row.get("call_id") == call_id)]
    if len(fallbacks) > 1:
        raise ResumeEvidenceError("model output has multiple model input fallbacks")
    selected_input = inputs[0]
    expected_name = "model-input"
    if fallbacks:
        fallback = fallbacks[0]
        if not (int(selected_input["seq"]) < int(fallback["seq"])
                < int(output_row["seq"])):
            raise ResumeEvidenceError(
                "model input fallback is not between intent and output"
            )
        selected_input = fallback
        expected_name = "model-input-fallback"
    model_input = _validate_model_input(_event_result_json(
        manager, run_id, selected_input, expected_name=expected_name,
        max_result_bytes=max_result_bytes, budget=budget,
    ))
    if fallbacks and model_input.get("reason") != "keat_final_revocation":
        raise ResumeEvidenceError("model input fallback has an invalid reason")
    model_output = _validate_model_output(_event_result_json(
        manager, run_id, output_row, expected_name="model-output",
        max_result_bytes=max_result_bytes, budget=budget,
    ))
    return model_input, model_output


def _saved_pointer_catalog(value: dict) -> list | None:
    try:
        return tool_offerings.saved_pointer_catalog(value)
    except tool_offerings.ToolOfferingError as exc:
        raise ResumeEvidenceError(str(exc)) from exc


def validate_offering_pair(checkpoint: dict | None, model_input: dict) -> None:
    if checkpoint is None:
        if "tool_profile" in model_input:
            raise ResumeEvidenceError("profiled model input lacks its run checkpoint")
        return
    if "tool_profile" in checkpoint or "tool_profile" in model_input:
        if any(checkpoint.get(key) != model_input.get(key)
               for key in ("tool_profile", "catalog", "tools")):
            raise ResumeEvidenceError("checkpoint and model input disagree on the saved tool profile")
    elif ("tool_catalog" in checkpoint and "tool_catalog" in model_input
          and checkpoint["tool_catalog"] != model_input["tool_catalog"]):
        raise ResumeEvidenceError("checkpoint and model input disagree on the saved pointer catalog")


def resume_tool_intent(name: str, raw_input: dict, offered: frozenset[str],
                       catalog: dict | None, *, state: ToolState,
                       hourly_run: bool, case_run: bool = False, recorded_refusal: bool = False,
                       ) -> tuple[str, dict, bool]:
    """Reconstruct the dispatch identity from the saved model block."""
    if name != "call":
        return name, tool_offerings.dispatch_input(name, raw_input), False
    target = tool_offerings.pointer_target(raw_input)
    if recorded_refusal and catalog is not None:
        if state == "pending_start":
            raise ResumeEvidenceError("pointer refusal lacks a durable dispatch record")
        return name, tool_offerings.dispatch_input(name, raw_input), False
    # Historical wrapped closing/review records have their own completion proof.
    # Other legacy calls can use only hands evidenced by the offered list.
    legacy_closing = (hourly_wrapped_closing_intent(name, raw_input)
                      if catalog is None and hourly_run else None)
    if legacy_closing is not None:
        inner, args = legacy_closing
    elif catalog is None and target == "coding_review":
        try:
            inner, args = target, tool_offerings.parse_call_args(raw_input.get("args_json"))
        except (ValueError, RecursionError) as exc:
            raise ResumeEvidenceError(f"wrapped {target} has malformed arguments") from exc
    else:
        if catalog is None and target and target != "call" and target not in offered:
            raise ResumeEvidenceError(f"legacy pointer {target!r} lacks saved catalog evidence")
        inner, args, refusal = tool_offerings.resolve_pointer_call(
            raw_input, catalog if catalog is not None else sorted(offered),
        )
        if refusal:
            return name, tool_offerings.dispatch_input(name, raw_input), False
    wrapped_closing = (hourly_run or case_run) and inner in _HOURLY_CLOSING_TOOLS
    if inner == "coding_review" and state != "completed":
        raise ResumeEvidenceError("unsettled wrapped coding_review requires explicit recovery")
    if wrapped_closing and state != "completed":
        raise ResumeEvidenceError(
            "case_unconfirmed_closing_hand" if case_run else
            "wrapped hourly closing intent has no completed hand. Resume requires an accepted ResultRef"
        )
    return inner, tool_offerings.dispatch_input(inner, args), wrapped_closing


def _tool_calls_for_output(manager: RunManagerReader, run_id: str, output_row: dict,
                           output: dict, events: list[dict], model_input: dict,
                           outstanding: dict[str, dict], *,
                           max_result_bytes: int,
                           outbound_roots: Sequence[str | os.PathLike[str]],
                           hourly_run: bool = False, case_run: bool = False,
                           budget: _EvidenceBudget | None = None,
                           ) -> tuple[tuple[ToolCallResume, ...],
                                      tuple[OutboundDescriptor, ...]]:
    blocks = output.get("blocks") or []
    raw_calls = [block for block in blocks
                 if isinstance(block, dict) and block.get("type") == "tool_use"]
    if output.get("stop_reason") == "tool_use" and not raw_calls:
        raise ResumeEvidenceError("tool_use model output has no tool_use blocks")
    ids: set[str] = set()
    plans: list[ToolCallResume] = []
    result_outbound: list[OutboundDescriptor] = []
    result_queue_ids: set[str] = set()
    output_seq = int(output_row["seq"])
    offered_tools = _offered_tool_names(model_input)
    catalog_rows = _saved_pointer_catalog(model_input)
    catalog = {row["name"]: row for row in catalog_rows} if catalog_rows is not None else None
    for index, block in enumerate(raw_calls, 1):
        if budget is not None and index % 128 == 1:
            budget.check_time("reconstructing model tool evidence")
        call_id = str(block.get("id") or "")
        name = str(block.get("name") or "")
        raw_input = block.get("input")
        if (not call_id or call_id in ids or not name or not isinstance(raw_input, dict)):
            raise ResumeEvidenceError("model tool block id/name/input is malformed")
        if name not in offered_tools:
            raise ResumeEvidenceError(
                f"model requested tool {name!r} that was not in its exact input")
        ids.add(call_id)
        starts = [row for row in events
                  if row.get("kind") == "tool_started" and row.get("call_id") == call_id]
        if starts and (len(starts) != 1 or int(starts[0]["seq"]) <= output_seq):
            raise ResumeEvidenceError(f"tool {call_id} has invalid start ordering")
        started = starts[0] if starts else {}
        state = ("pending_start" if not starts else
                 "outstanding" if call_id in outstanding else "completed")
        recorded_refusal = (name == started.get("tool") == "call"
                            and started.get("side_effect") is False
                            and started.get("idempotent") is True
                            and not started.get("idempotency_key"))
        name, call_input, wrapped = resume_tool_intent(
            name, raw_input, offered_tools, catalog, state=state,
            hourly_run=hourly_run, case_run=case_run, recorded_refusal=recorded_refusal,
        )
        if not starts:
            plans.append(ToolCallResume(
                call_id=call_id, name=name, input=copy.deepcopy(call_input),
                state="pending_start",
            ))
            continue
        # Older review calls may already have been admitted with nulls removed.
        # For an existing start, retain the exact recorded invocation.
        review_input = call_input
        if (name == "coding_review"
                and started.get("args") == (normalized := tool_offerings.without_nulls(call_input))):
            call_input = normalized
        if (started.get("tool") != name or started.get("args") != call_input
                or (name == "call" and not recorded_refusal)):
            raise ResumeEvidenceError(f"tool {call_id} intent differs from model block")
        if call_id in outstanding:
            if name == "coding_review":
                from forge_review import validate_call
                try:
                    validate_call(review_input)
                except (TypeError, ValueError) as exc:
                    raise ResumeEvidenceError("outstanding coding_review has invalid public arguments") from exc
            read_only = started.get("side_effect") is False
            keyed_idempotent = (
                started.get("side_effect") is True
                and started.get("idempotent") is True
                and bool(str(started.get("idempotency_key") or "").strip())
            )
            plans.append(ToolCallResume(
                call_id=call_id, name=name, input=copy.deepcopy(call_input),
                state="outstanding", replayable=bool(read_only or keyed_idempotent),
                replay_basis=("read_only" if read_only else
                              "idempotency_key" if keyed_idempotent else ""),
            ))
            continue
        results = [row for row in events
                   if (row.get("kind") == "tool_result" and row.get("call_id") == call_id
                       and int(row.get("seq") or 0) > int(started["seq"]))]
        if len(results) != 1:
            raise ResumeEvidenceError(f"completed tool {call_id} has no unique ResultRef")
        ref = _validate_result_ref(run_id, results[0].get("result"))
        read_full_result_bytes(
            manager, run_id, ref, max_bytes=max_result_bytes, budget=budget,
        )
        if results[0].get("name") != name:
            raise ResumeEvidenceError(f"tool {call_id} result name differs from intent")
        metadata = results[0].get("metadata")
        if recorded_refusal and metadata != {
            "schema": TOOL_RESULT_METADATA_SCHEMA, "outcome": "refused", "outbound": [],
        }:
            raise ResumeEvidenceError("pointer refusal has no inert ResultRef")
        closing_word = (
            accepted_closing_word(name, call_input, metadata)
            if hourly_run or case_run else None
        )
        closing_refused = False
        if wrapped and closing_word is None:
            # First verify the inert refusal in isolation. Only a complete batch
            # with a proven acceptance may use it, regardless of its position.
            closing_refused = _inert_closing_refusal(metadata)
            if not closing_refused:
                raise ResumeEvidenceError("wrapped hourly closing hand was not accepted")
        plans.append(ToolCallResume(
            call_id=call_id, name=name, input=copy.deepcopy(call_input),
            state="completed", result_ref=ref, closing_word=closing_word,
            closing_refused=closing_refused,
        ))
        for descriptor in _result_outbound_descriptors(
                results[0], run_id=run_id, allowed_roots=outbound_roots,
                budget=budget):
            if descriptor.queue_id in result_queue_ids:
                raise ResumeEvidenceError(
                    "atomic tool results duplicate an outbound queue id")
            result_queue_ids.add(descriptor.queue_id)
            result_outbound.append(descriptor)
    unrelated = sorted(set(outstanding).difference(ids))
    if unrelated:
        raise ResumeEvidenceError(
            "outstanding tools do not belong to the latest model response: "
            + ", ".join(unrelated)
        )
    return tuple(plans), tuple(result_outbound)


def _hourly_batch_closing_words(
    manager: RunManagerReader, run_id: str, output_seq: int, end_seq: int,
    events: list[dict], calls: tuple[ToolCallResume, ...], *,
    checkpoint: dict | None, max_result_bytes: int, budget: _EvidenceBudget,
) -> tuple[tuple[str, dict[str, str]], ...]:
    """Prove closing acceptances on either side of checkpoint, never nested replay."""
    outcome_kinds = TOOL_OUTCOME_KINDS | {"tool_uncertain_error", "tool_side_effect_pending"}
    by_id: dict[str, dict[str, list[dict]]] = {}
    prior_row = None
    prior_wait = False
    top = {call.call_id for call in calls}
    closing_ids: set[str] = set()
    has_acceptance = False
    for index, row in enumerate(events):
        if index % 512 == 0:
            budget.check_time("indexing hourly closing evidence")
        kind, seq = row["kind"], row["seq"]
        if seq > output_seq:
            if kind in {"tool_started", "hand_requested"} and row.get("tool") in _HOURLY_CLOSING_TOOLS:
                closing_ids.add(str(row.get("call_id") or ""))
            elif kind == "tool_result" and row.get("name") in _HOURLY_CLOSING_TOOLS:
                closing_ids.add(str(row.get("call_id") or ""))
                metadata = row.get("metadata")
                has_acceptance |= isinstance(metadata, dict) and metadata.get("outcome") == "ok"
        if seq < output_seq:
            if kind == "run_checkpoint":
                prior_row, prior_wait = row, False
            elif (kind == "status_changed" and row.get("to_status") == "paused"
                  and _her_word_wait(row) is not None):
                prior_wait = True
        if row.get("call_id") and (kind in outcome_kinds or kind in {"tool_started", "hand_requested"}):
            bucket = "outcome" if kind in outcome_kinds else kind
            by_id.setdefault(row["call_id"], {}).setdefault(bucket, []).append(row)
    if not has_acceptance and any(call.closing_refused for call in calls):
        raise ResumeEvidenceError("wrapped refusal requires an accepted closing word in the same batch")
    if not has_acceptance and checkpoint is None and closing_ids <= top:
        # Ordinary pre-checkpoint recovery may still resolve pending calls.
        return ()
    if prior_row is not None and not prior_wait:
        prior = _checkpoint_value(manager, run_id, prior_row, max_result_bytes=max_result_bytes,
                                  budget=budget).get("work_loop")
        # The live hourly loop does not start another batch after a closing
        # word; a durable authored wait is the only reopening exception here.
        if isinstance(prior, dict) and (prior.get("finished") or prior.get("finish_note")
                                        or prior.get("control") is not None):
            raise ResumeEvidenceError("hourly checkpoint follows a prior unconsumed closing state")

    def completed(call_id: str) -> tuple[dict, dict]:
        kinds = by_id.get(call_id, {})
        starts, outcomes = kinds.get("tool_started", []), kinds.get("outcome", [])
        if len(starts) != 1 or len(outcomes) != 1 or outcomes[0]["kind"] != "tool_result":
            raise ResumeEvidenceError("hourly checkpoint lacks a unique completed tool receipt")
        start, result = starts[0], outcomes[0]
        if not output_seq < start["seq"] < result["seq"] < end_seq:
            raise ResumeEvidenceError("hourly batch/checkpoint ordering crosses a tool receipt")
        if start.get("tool") != result.get("name") or not isinstance(start.get("args"), dict):
            raise ResumeEvidenceError("hourly checkpoint has a mismatched tool receipt")
        return start, result

    previous_result_seq = output_seq
    for call in calls:
        if call.state != "completed":
            raise ResumeEvidenceError("hourly checkpoint has an incomplete model tool batch")
        start, result = completed(call.call_id)
        if start["seq"] <= previous_result_seq:
            raise ResumeEvidenceError("hourly checkpoint ordering differs from model tool order")
        if by_id[call.call_id].get("hand_requested"):
            raise ResumeEvidenceError("hourly batch mixes model and nested call identities")
        previous_result_seq = result["seq"]

    checked_nested: set[str] = set()

    def check_parent(child_id: str) -> None:
        seen: set[str] = set()
        while child_id not in top and child_id not in checked_nested:
            budget.check_time("verifying nested closing parent chain")
            if child_id in seen or not re.fullmatch(r"hand-[0-9a-f]{64}", child_id):
                raise ResumeEvidenceError("invalid nested closing parent chain")
            seen.add(child_id)
            child_start, child_result = completed(child_id)
            requests = by_id[child_id].get("hand_requested", [])
            if len(requests) != 1:
                raise ResumeEvidenceError("nested closing parent request is not unique")
            request = requests[0]
            parent_id = request.get("parent_call_id")
            if not isinstance(parent_id, str) or parent_id not in by_id:
                raise ResumeEvidenceError("missing nested closing parent")
            parent_start, parent_result = completed(parent_id)
            if (parent_start.get("tool") not in _HOURLY_BRIDGE_TOOLS
                    or not parent_start["seq"] < request["seq"] < child_start["seq"]
                    < child_result["seq"] < parent_result["seq"]):
                raise ResumeEvidenceError("nested closing parent interval is invalid")
            parent_meta = parent_result.get("metadata")
            if (not isinstance(parent_meta, dict)
                    or parent_meta.get("schema") != TOOL_RESULT_METADATA_SCHEMA
                    or parent_meta.get("outcome") not in {"ok", "failed"}):
                raise ResumeEvidenceError("nested closing parent has an unproved outcome")
            digest = hashlib.sha256(json.dumps(
                child_start["args"], sort_keys=True, ensure_ascii=False,
            ).encode()).hexdigest()
            if (request.get("tool") != child_start["tool"]
                    or request.get("receipt_key") != "hand-request:" + child_id
                    or request.get("intent_sha256") != digest):
                raise ResumeEvidenceError("nested closing intent differs from its request")
            read_full_result_bytes(manager, run_id, child_result.get("result"),
                                   max_bytes=max_result_bytes, budget=budget)
            child_id = parent_id
        checked_nested.update(seen)

    words: list[tuple[int, str, dict[str, str]]] = []
    for call_id in sorted(closing_ids):
        # When no word was accepted, leave ordinary top-level outcomes alone.
        if not has_acceptance and call_id in top:
            continue
        start, result = completed(call_id)
        metadata = result.get("metadata")
        if call_id not in top:
            check_parent(call_id)
        if _inert_closing_refusal(metadata):
            continue
        name = start["tool"]
        word = accepted_closing_word(name, start["args"], metadata)
        if word is None:
            raise ResumeEvidenceError("hourly batch has an invalid closing acceptance or refusal")
        if call_id not in top and (metadata.get("outbound") != [] or "nested_images" in metadata):
            raise ResumeEvidenceError("nested closing acceptance carries outbound or images")
        words.append((result["seq"], name, word))

    ordered = tuple((name, word) for _, name, word in sorted(words, key=lambda item: item[0]))
    if checkpoint is not None:
        state = checkpoint.get("work_loop")
        expected = hourly_closing_slots(ordered)
        if (not isinstance(state, dict) or state.get("schema") != "praxis.work-loop-state.v1"
                or state.get("finished") is not expected["finished"]
                or any(state.get(slot) != value for slot, value in expected.items())):
            raise ResumeEvidenceError("hourly checkpoint closing state differs from WAL acceptances")
    return ordered


def prove_live_closing_batch(
    manager: RunManagerReader, plan: ResumePlan, *,
    outbound_roots: Sequence[str | os.PathLike[str]],
) -> tuple[tuple[str, dict[str, str]], ...]:
    """Re-prove the exact batch after pending hands ran under the resume lease."""
    case_run = is_case_return(plan.context)
    if not (case_run or is_hourly_self_run(plan.context)):
        raise ResumeEvidenceError("invalid_private_closing_context")
    budget = _EvidenceBudget(DEFAULT_MAX_EVIDENCE_BYTES,
                             time.monotonic() + DEFAULT_MAX_PLANNING_SECONDS)
    run_id = plan.run_id
    before = manager.manifest(run_id)
    events = manager.events(run_id, strict=True, max_events=DEFAULT_MAX_EVENTS,
                            max_bytes=budget.max_bytes, deadline_monotonic=budget.deadline_monotonic)
    budget.account_events(events)
    _validate_events(run_id, events, before, budget=budget)
    output_row = next((row for row in reversed(events) if row["kind"] == "model_output"), None)
    if (before.get("status") != "running" or output_row is None
            or output_row["seq"] > plan.event_seq
            or any(row["kind"] in {"model_input", "model_started", "model_input_fallback", "run_checkpoint"}
                   for row in events[output_row["seq"]:])):
        raise ResumeEvidenceError("live closing proof no longer has the planned tool frontier")
    max_result_bytes = 64 * 1024 * 1024
    model_input, model_output = _model_pair(
        manager, run_id, output_row, events, max_result_bytes=max_result_bytes, budget=budget)
    if (model_input != plan.model_input or model_output != plan.model_output
            or model_output["stop_reason"] != "tool_use"):
        raise ResumeEvidenceError("live closing proof differs from the planned model batch")
    outstanding = manager.outstanding_tools(
        run_id, max_events=DEFAULT_MAX_EVENTS, max_bytes=budget.max_bytes,
        deadline_monotonic=budget.deadline_monotonic)
    calls, outbound = _tool_calls_for_output(
        manager, run_id, output_row, model_output, events, model_input,
        outstanding, max_result_bytes=max_result_bytes, outbound_roots=outbound_roots,
        hourly_run=not case_run, case_run=case_run, budget=budget)
    if outstanding or any(call.state != "completed" for call in calls):
        raise ResumeEvidenceError("live hourly batch did not finish all planned hands")
    words = _hourly_batch_closing_words(
        manager, run_id, output_row["seq"], before["event_seq"] + 1,
        events, calls, checkpoint=None, max_result_bytes=max_result_bytes, budget=budget)
    after = manager.manifest(run_id)
    if any(after.get(key) != before.get(key) for key in ("status", "revision", "event_seq")):
        raise ResumeEvidenceError("run changed during live hourly closing proof")
    if case_run and outbound and words:
        raise ResumeEvidenceError('case_closing_with_outbound')
    return () if outbound else words


def _base_plan(run_id: str, kind: PlanKind, status: str, reason: str, *,
               manifest: dict, context: RunContext | None, auto_resume: bool = False,
               **kwargs: Any) -> ResumePlan:
    return ResumePlan(
        run_id=run_id, kind=kind, status=status, reason=reason,
        revision=int(manifest.get("revision") or 0),
        event_seq=int(manifest.get("event_seq") or 0),
        auto_resume=auto_resume, context=context, **kwargs,
    )


@frame_language.pinned
def plan_resume(manager: RunManagerReader, run_id: str, *,
                outbound_roots: Sequence[str | os.PathLike[str]] = (),
                max_result_bytes: int = 64 * 1024 * 1024,
                max_evidence_bytes: int = DEFAULT_MAX_EVIDENCE_BYTES,
                max_events: int = DEFAULT_MAX_EVENTS,
                max_planning_seconds: float = DEFAULT_MAX_PLANNING_SECONDS) -> ResumePlan:
    """Reduce durable evidence to a strict plan without changing run state.

    The returned ``revision`` and ``event_seq`` are a lease, not decoration: an
    executor must reject the plan if either value changed before it acquires
    execution ownership.
    """

    context: RunContext | None = None
    manifest: dict = {"revision": 0, "event_seq": 0, "status": "unknown"}
    try:
        evidence_cap = _integer(
            max_evidence_bytes, "max_evidence_bytes", minimum=1,
        )
        event_cap = _integer(max_events, "max_events", minimum=1)
        if (isinstance(max_planning_seconds, bool)
                or not isinstance(max_planning_seconds, (int, float))
                or not math.isfinite(float(max_planning_seconds))
                or max_planning_seconds <= 0):
            raise ResumeEvidenceError("max_planning_seconds must be > 0")
        budget = _EvidenceBudget(
            max_bytes=evidence_cap,
            deadline_monotonic=time.monotonic() + float(max_planning_seconds),
        )
        budget.check_time("starting resume planning")
        before = manager.manifest(run_id)
        budget.check_time("reading manifest")
        manifest = copy.deepcopy(before)
        events = manager.events(
            run_id, strict=True, max_events=event_cap,
            max_bytes=evidence_cap,
            deadline_monotonic=budget.deadline_monotonic,
        )
        budget.account_events(events)
        context = manager.context(run_id)
        budget.check_time("reading RunContext")
        summary = manager.status(
            run_id, max_events=event_cap, max_bytes=evidence_cap,
            deadline_monotonic=budget.deadline_monotonic,
        )
        budget.check_time("reducing public status")
        outstanding = manager.outstanding_tools(
            run_id, max_events=event_cap, max_bytes=evidence_cap,
            deadline_monotonic=budget.deadline_monotonic,
        )
        budget.check_time("reducing outstanding tools")
        _validate_snapshot(
            run_id, manifest, summary, context, events, outstanding,
            budget=budget,
        )
        budget.check_time("validating durable snapshot")
        status = str(manifest.get("status") or "")
        control = dict(manifest.get("control") or {})

        after = manager.manifest(run_id)
        budget.check_time("checking planning lease")
        stable_fields = ("revision", "event_seq", "status", "updated_at")
        if any(after.get(key) != manifest.get(key) for key in stable_fields):
            raise ResumeEvidenceError("run changed while its resume evidence was read")

        if status in _TERMINAL:
            return _base_plan(
                run_id, "not_resumable", status, f"run is terminal ({status})",
                manifest=manifest, context=context,
            )
        if control.get("action"):
            return _base_plan(
                run_id, "blocked", status,
                f"durable {control.get('action')} control is pending",
                manifest=manifest, context=context,
                diagnostics=(str(control.get("requested_by") or "unknown actor"),),
            )
        pause_row = _latest_status_change(events, "paused") if status == "paused" else None
        recovery_pause = _is_recovery_pause(events, status, control)
        if (pause_row and not recovery_pause
                and pause_row.get("control_action") in {
                    "pause", "cancel_pending", "resolve_in_doubt",
                }):
            return _base_plan(
                run_id, "blocked", status,
                f"paused by audited control {pause_row.get('control_action')}",
                manifest=manifest, context=context,
                diagnostics=(str(pause_row.get("requested_by") or "unknown actor"),),
            )
        if status == "running":
            return _base_plan(
                run_id, "not_resumable", status, "run is already executing",
                manifest=manifest, context=context,
            )
        if status == "pending":
            return _base_plan(
                run_id, "not_resumable", status, "run has not started",
                manifest=manifest, context=context,
            )

        intent = _transport_intent(run_id, context, events)
        if intent is not None:
            non_transport = [
                call_id for call_id, row in outstanding.items()
                if (row.get("tool") not in {"telegram.deliver", "telegram.send_media"})
            ]
            if non_transport:
                raise ResumeEvidenceError(
                    "Telegram intent coexists with unfinished model tools: "
                    + ", ".join(sorted(non_transport))
                )
            # Transport may have crashed after persisting its parent intent but
            # before copying every checkpointed media descriptor into the
            # durable media queue.  Restore inert, hash-verified descriptors so
            # the transport reconciler can finish that handoff without a model.
            transport_checkpoint: dict | None = None
            transport_outbound: tuple[OutboundDescriptor, ...] = ()
            intent_args = dict(intent.get("args") or {})
            expected_ids = [str(value) for value
                            in intent_args.get("media_queue_ids") or ()]
            expected_count = _integer(
                intent_args.get("media_count"), "telegram.deliver.media_count",
            )
            if not expected_count and expected_ids:
                raise ResumeEvidenceError(
                    "Telegram zero-media intent carries queue ids")
            if expected_count and (len(expected_ids) != expected_count
                                   or len(expected_ids) != len(set(expected_ids))):
                raise ResumeEvidenceError(
                    "Telegram media intent has no exact ordered queue ids")
            completed_ids = _completed_transport_media(
                manager, run_id, events, max_result_bytes=max_result_bytes,
                budget=budget,
            )
            if completed_ids.difference(expected_ids):
                raise ResumeEvidenceError(
                    "Telegram media receipt does not belong to the parent intent")
            # Отказ навсегда — терминальный исход этого слота медиа, а не долг:
            # staged-файл уже честно удалён, и восстанавливать нечего.
            refused_ids = _permanently_refused_media(events)
            if refused_ids.difference(expected_ids):
                raise ResumeEvidenceError(
                    "permanent media refusal does not belong to the parent intent")
            pending_ids = [item for item in expected_ids
                           if item not in completed_ids and item not in refused_ids]
            checkpoint_rows = [row for row in events if row.get("kind") == "run_checkpoint"]
            if checkpoint_rows:
                transport_checkpoint = _checkpoint_value(
                    manager, run_id, checkpoint_rows[-1],
                    max_result_bytes=max_result_bytes, budget=budget,
                )
                if pending_ids:
                    checkpoint_media = _checkpoint_for_media_ids(
                        transport_checkpoint, pending_ids,
                    )
                    transport_outbound = restore_outbound_descriptors(
                        checkpoint_media, run_id=run_id,
                        allowed_roots=outbound_roots, budget=budget,
                    )
            elif pending_ids:
                raise ResumeEvidenceError(
                    "Telegram media intent has no durable outbound checkpoint")
            return _base_plan(
                run_id, "transport_owned", status,
                "Telegram delivery intent already owns the authored output",
                manifest=manifest, context=context,
                transport_intent=intent, checkpoint=transport_checkpoint,
                outbound=transport_outbound,
            )
        if status == "in_doubt":
            # ⚠ План говорил «требуется явное сведение» и не называл ни ЧТО повисло, ни
            # чем это закрывают. Живьём такой ран висел пятые сутки
            # (run-20260722T161431426971Z-4387367e, незакрытый `narrate`), молча светясь
            # в её list_active_runs. Имена рук и имя её собственного инструмента едут в
            # `reason`; `diagnostics` остаётся ровно списком call_id — это машинное поле,
            # на его форму опираются вызывающие.
            named = ", ".join(
                f"{call_id} ({str((row or {}).get('tool') or 'unknown tool')})"
                for call_id, row in sorted(outstanding.items())
            )
            return _base_plan(
                run_id, "in_doubt", status,
                "uncertain non-transport effect requires explicit reconciliation"
                + (f"; outstanding: {named}; Praxis closes these with reconcile_run"
                   if named else ""),
                manifest=manifest, context=context,
                diagnostics=tuple(sorted(outstanding)),
            )
        if status == "blocked":
            # Её «упёрлась» автомат не поднимает намеренно: препятствие никуда не делось
            # оттого, что прошёл час. Но и молчать о нём нельзя — план называет её словами
            # то, чем именно она упёрлась, иначе `blocked` неотличим от сбоя планировщика.
            blocked_row = _latest_status_change(events, "blocked")
            said = (((blocked_row or {}).get("details") or {}).get("task_control")
                    if isinstance((blocked_row or {}).get("details"), dict) else None)
            blocker = str((said or {}).get("blocker") or "") if isinstance(said, dict) else ""
            return _base_plan(
                run_id, "blocked", status,
                ("она сказала «упёрлась»: " + blocker) if blocker else
                "run is blocked without a transport-owned recovery intent",
                manifest=manifest, context=context,
            )
        case_run = is_case_return(context)
        her_wait = _her_word_wait(pause_row) if status == "paused" else None
        if case_run and her_wait is not None:
            # Only the case itself owns a deferred return; task_control accepts done only.
            raise ResumeEvidenceError('case_invalid_wait')
        road_wait = _road_wait(pause_row) if status == "paused" else None
        if her_wait is not None:
            # ⚠ ЗДЕСЬ КОНЧАЛАСЬ ЕЁ РАБОТА. Пауза, поставленная её же словом «жду», не
            # входила в множество дословных строк ниже — и ход уходил в `blocked`, то есть
            # в noop навсегда. Теперь у «жду» есть срок, и до срока это ВИДИМОЕ ожидание с
            # названным моментом, а не тишина.
            due = str(her_wait.get("not_before") or "")
            if due and _utc_now_iso() < due:
                waiting_for = str(her_wait.get("wake_on") or "")
                return _base_plan(
                    run_id, "blocked", status,
                    "её «жду» ещё не наступило: не раньше %s%s" % (
                        due, (" · ждёт: " + waiting_for) if waiting_for else ""),
                    manifest=manifest, context=context,
                    # Машинная метка, а не текст: по ней возобновление отличает «работа
                    # ждёт своего срока» от «работа застряла» и не копит ей отсрочку за
                    # ожидание, которое само же и назначило.
                    diagnostics=(WAIT_NOT_DUE,),
                )
        elif road_wait is not None:
            due = str(road_wait.get("not_before") or "")
            if due and _utc_now_iso() < due:
                return _base_plan(
                    run_id, "blocked", status,
                    frame_language.text("helper.run_resume.road_wait_not_due", p0=due),
                    manifest=manifest, context=context, diagnostics=(WAIT_NOT_DUE,),
                )
        elif status != "paused" or not recovery_pause:
            return _base_plan(
                run_id, "blocked", status,
                "pause is not an automatic process-recovery pause",
                manifest=manifest, context=context,
            )

        outputs = [row for row in events if row.get("kind") == "model_output"]
        checkpoints = [row for row in events if row.get("kind") == "run_checkpoint"]
        latest_output = outputs[-1] if outputs else None
        latest_checkpoint = checkpoints[-1] if checkpoints else None
        checkpoint: dict | None = None
        outbound: tuple[OutboundDescriptor, ...] = ()
        if latest_checkpoint is not None:
            checkpoint = _checkpoint_value(
                manager, run_id, latest_checkpoint,
                max_result_bytes=max_result_bytes, budget=budget,
            )

        checkpoint_for_proof = checkpoint
        hourly_closing = is_hourly_self_run(context)
        private_closing = hourly_closing or case_run
        if her_wait is not None:
            # Её «жду» дождалось срока. Продолжать надо РАБОТУ, а не доставлять последнюю
            # реплику: ниже её ждал бы `authored_output` — «текст готов, осталось отдать»,
            # то самое третье место, где её заметку принимали за ответ.
            if checkpoint is None:
                return _base_plan(
                    run_id, "not_resumable", status,
                    "её «жду» продолжать неоткуда: у хода нет ни одной точки продолжения",
                    manifest=manifest, context=context,
                )
            if outstanding:
                raise ResumeEvidenceError("her wait coexists with unfinished tool calls")
            outbound = restore_outbound_descriptors(
                checkpoint, run_id=run_id, allowed_roots=outbound_roots, budget=budget,
            )
            return _base_plan(
                run_id, "continue_checkpoint", status,
                "её «жду» дождалось срока: продолжаем ТУ ЖЕ работу с последней точки",
                manifest=manifest, context=context, auto_resume=True,
                checkpoint=_checkpoint_after_her_word(
                    checkpoint, her_wait, str((pause_row or {}).get("at") or ""),
                    hourly=hourly_closing),
                outbound=outbound,
            )

        if road_wait is not None:
            if checkpoint is None:
                return _base_plan(
                    run_id, "not_resumable", status,
                    frame_language.text("helper.run_resume.road_wait_no_checkpoint"),
                    manifest=manifest, context=context)
            pause_details = (pause_row or {}).get("details") or {}
            expected_ref = pause_details.get("checkpoint") or {}
            actual_ref = latest_checkpoint.get("result") or {}
            if (not expected_ref.get("result_id")
                    or expected_ref.get("result_id") != actual_ref.get("result_id")):
                raise ResumeEvidenceError("road wait checkpoint does not match its exact resume ref")
            if outstanding:
                raise ResumeEvidenceError("road wait coexists with unfinished tool calls")
            outbound = restore_outbound_descriptors(
                checkpoint, run_id=run_id, allowed_roots=outbound_roots, budget=budget)
            return _base_plan(
                run_id, "continue_checkpoint", status,
                frame_language.text(
                    "helper.run_resume.road_wait_continue",
                    p0=str(road_wait.get("attempt") or 0),
                    p1=str(road_wait.get("limit") or 0)),
                manifest=manifest, context=context, auto_resume=True,
                checkpoint=checkpoint, outbound=outbound)

        import work_closing
        consumed_wait_row = None
        if latest_checkpoint is not None and (hourly_closing or work_closing.linked(context)
                                              or (context.kind == 'task_window' and context.work_alarm_id
                                                  and context.work_id)):
            consumed_wait_row = _landed_wait(events, latest_checkpoint["seq"])
            if consumed_wait_row is not None:
                if not hourly_closing and _checkpoint_control(checkpoint) != consumed_wait_row["details"].get("task_control"):
                    raise ResumeEvidenceError("linked wait differs from its checkpoint")
                checkpoint = _checkpoint_after_her_word(
                    checkpoint, _her_word_wait(consumed_wait_row), consumed_wait_row["at"],
                    hourly=hourly_closing)

        # A model_input/model_started/model_input_fallback newer than the latest
        # durable output is a crashed model request, not permission to fall back
        # to an older answer. A preceding checkpoint is the only supported exact
        # restart boundary.
        model_frontier = [row for row in events if row.get("kind") in {
            "model_input", "model_started", "model_input_fallback", "model_output",
        }]
        newest_model_event = model_frontier[-1] if model_frontier else None
        if (newest_model_event is not None
                and newest_model_event.get("kind") != "model_output"
                and (latest_output is None
                     or int(newest_model_event["seq"]) > int(latest_output["seq"]))):
            if latest_checkpoint is None:
                return _base_plan(
                    run_id, "not_resumable", status,
                    "interrupted model request has no preceding tool-loop checkpoint",
                    manifest=manifest, context=context,
                )
            if int(latest_checkpoint["seq"]) >= int(newest_model_event["seq"]):
                raise ResumeEvidenceError("checkpoint ordering crosses an unfinished model request")
            if outstanding:
                raise ResumeEvidenceError("unfinished model request coexists with outstanding tools")
            if consumed_wait_row is None and context.kind in work_loop.WORK_KINDS:
                control = _checkpoint_control(checkpoint)
                if control and control['action'] == 'wait':
                    landed = _landed_wait(events, latest_checkpoint['seq'])
                    if (landed and landed['seq'] < newest_model_event['seq']
                            and landed.get('from_status') == 'running'
                            and landed['details'].get('task_control') == control):
                        checkpoint = _checkpoint_after_her_word(
                            checkpoint, _her_word_wait(landed), landed['at'])
            # A refused exit checkpoints the inert call/result pair even without
            # a profile ledger. Keep later owner input on the same exact prefix.
            refused_chat = context.kind == 'chat_turn' and any(
                e['kind'] == 'work_exit_refused' and e['seq'] < latest_checkpoint['seq']
                for e in events)
            if checkpoint.get("schema") == CHECKPOINT_SCHEMA_V2 or refused_chat:
                latest_input = next(row for row in reversed(model_frontier)
                                    if row.get("call_id") == newest_model_event["call_id"]
                                    and row["kind"] in {"model_input", "model_input_fallback"})
                interrupted_input = _validate_model_input(_event_result_json(
                    manager, run_id, latest_input, expected_name=latest_input["kind"].replace("_", "-"),
                    max_result_bytes=max_result_bytes, budget=budget,
                ))
                validate_offering_pair(checkpoint, interrupted_input)
                if (latest_input["kind"] == "model_input_fallback"
                        and interrupted_input.get("reason") != "keat_final_revocation"):
                    raise _inbox_error("fallback_reason")
                if context.kind == "chat_turn" and not any(
                        row['kind'] == 'model_failed' and row.get('group_not_dispatched')
                        and row.get('call_id') == latest_input['call_id'] for row in events):
                    if (latest_input["seq"] <= latest_checkpoint["seq"] or any(
                            row["kind"] in _INBOX_EFFECT_EVENTS
                            for row in events[latest_checkpoint["seq"]:])):
                        raise _inbox_error("checkpoint_boundary")
                    checkpoint = _with_interrupted_inbox(checkpoint, interrupted_input)
            outbound = restore_outbound_descriptors(
                checkpoint, run_id=run_id, allowed_roots=outbound_roots,
                budget=budget,
            )
            return _base_plan(
                run_id, "continue_checkpoint", status,
                "retry the interrupted model request from its preceding exact checkpoint",
                manifest=manifest, context=context, auto_resume=True,
                checkpoint=checkpoint, outbound=outbound,
            )

        truncations = [row for row in events if row.get("kind") == "model_truncated"]
        latest_truncation = truncations[-1] if truncations else None
        if (latest_output is not None and latest_truncation is not None
                and int(latest_truncation["seq"]) >= int(latest_output["seq"])):
            if latest_checkpoint is None:
                return _base_plan(
                    run_id, "not_resumable", status,
                    frame_language.text("helper.run_resume.max_tokens_no_checkpoint"),
                    manifest=manifest, context=context)
            if int(latest_checkpoint["seq"]) <= int(latest_output["seq"]):
                return _base_plan(
                    run_id, "not_resumable", status,
                    frame_language.text("helper.run_resume.max_tokens_no_checkpoint"),
                    manifest=manifest, context=context)
            if outstanding:
                raise ResumeEvidenceError("truncated continuation coexists with outstanding tools")
            outbound = restore_outbound_descriptors(
                checkpoint, run_id=run_id, allowed_roots=outbound_roots, budget=budget)
            return _base_plan(
                run_id, "continue_checkpoint", status,
                frame_language.text("helper.run_resume.max_tokens_continue"),
                manifest=manifest, context=context, auto_resume=True,
                checkpoint=checkpoint, outbound=outbound)

        if latest_output is None:
            if latest_checkpoint is None:
                return _base_plan(
                    run_id, "not_resumable", status,
                    "recovery pause has no persisted model output or checkpoint",
                    manifest=manifest, context=context,
                )
            if outstanding:
                raise ResumeEvidenceError("checkpoint coexists with outstanding tools")
            outbound = restore_outbound_descriptors(
                checkpoint, run_id=run_id, allowed_roots=outbound_roots,
                budget=budget,
            )
            return _base_plan(
                run_id, "continue_checkpoint", status,
                "continue from the latest hash-verified tool-loop checkpoint",
                manifest=manifest, context=context, auto_resume=True,
                checkpoint=checkpoint, outbound=outbound,
            )

        model_input, model_output = _model_pair(
            manager, run_id, latest_output, events,
            max_result_bytes=max_result_bytes, budget=budget,
        )
        validate_offering_pair(checkpoint, model_input)
        output_seq = int(latest_output["seq"])
        checkpoint_seq = int(latest_checkpoint["seq"]) if latest_checkpoint else 0
        stop_reason = str(model_output.get("stop_reason") or "")

        if stop_reason != "tool_use":
            if checkpoint_seq > output_seq:
                previous_checkpoint = None
                if len(checkpoints) > 1:
                    prev = checkpoints[-2]
                    if prev["seq"] >= output_seq:
                        raise ResumeEvidenceError("multiple checkpoints follow one text output")
                    previous_checkpoint = _checkpoint_value(
                        manager, run_id, prev, max_result_bytes=max_result_bytes, budget=budget)
                    # Resuming an authored wait starts a fresh continuation budget.
                    wait = _landed_wait(events[:output_seq - 1], prev["seq"])
                    if wait is not None:
                        previous_checkpoint = _checkpoint_after_her_word(
                            previous_checkpoint, _her_word_wait(wait), wait["at"], hourly=hourly_closing)
                continued = _continued_note_checkpoint(checkpoint, previous_checkpoint, model_input, model_output)
                followup = (context.kind == "chat_turn" and context.scope == "owner"
                            and previous_checkpoint is not None
                            and _owner_followup_checkpoint(checkpoint, previous_checkpoint, model_input, model_output)
                            and not any(row["kind"] in _INBOX_EFFECT_EVENTS
                                        for row in events[checkpoints[-2]["seq"]:]))
                if not continued and not followup:
                    raise ResumeEvidenceError("checkpoint appears after a terminal model output")
                if outstanding:
                    raise ResumeEvidenceError("continued model output coexists with outstanding tools")
                outbound = restore_outbound_descriptors(
                    checkpoint, run_id=run_id, allowed_roots=outbound_roots, budget=budget,
                )
                return _base_plan(
                    run_id, "continue_checkpoint", status,
                    frame_language.text("helper.run_resume.inbox_continue") if followup else
                    "continue from the checkpoint of the authored work-loop note",
                    manifest=manifest, context=context, auto_resume=True,
                    checkpoint=checkpoint, outbound=outbound,
                )
            if outstanding:
                raise ResumeEvidenceError("terminal model output coexists with outstanding tools")
            if _authored_under_reply_hand(context, model_input):
                # ⚑ ЗДЕСЬ ВОССТАНОВЛЕНИЕ ВОЗВРАЩАЛО СТАРЫЙ КОНТРАКТ. Ниже стоит план
                # `authored_output` — «текст готов, осталось отдать». Для хода, где
                # реплика уходит рукой, это неправда: рукой уже сказано (или не сказано
                # ничего), а последний текст — заметка себе. Первый же рестарт отправлял
                # бы человеку мою внутреннюю запись, и никакая правка формулировок этого
                # не лечит: порок в том, ЧЕМ его считают.
                #
                # Образец рядом — её «жду» (выше): там тоже нельзя доставлять последнюю
                # реплику, и там тоже продолжают ТУ ЖЕ работу с последней точки.
                #
                # Почему продолжение безопасно именно здесь, хотя старому контракту оно
                # было запрещено: под старым терминальный текст И БЫЛ сообщением, и
                # переавторство означало второе сообщение человеку. Под новым текст не
                # несёт доставки вовсе, а каждая уже ушедшая реплика лежит в ленте точки
                # продолжения своей распиской («Отправила …») — я вижу, что уже сказала,
                # и повтор не рождается из незнания. Счётчик отправленного едет в той же
                # точке (`work_loop` в чекпойнте), поэтому исходящая граница после
                # продолжения по-прежнему отличит «сказала рукой» от «промолчала».
                #
                # Точку продолжения НЕ сужаем и НЕ обнуляем: обрыв процесса — не моё слово,
                # моё управление этим ходом ещё не сработало. Тем и отличается от соседа
                # выше: в `_checkpoint_after_her_word` слово как раз сработало, и потому
                # там оно из точки продолжения вычёркивается, а здесь — нет.
                if checkpoint is None:
                    # Точки продолжения нет — значит не было ни одного вызова инструмента,
                    # значит рукой не сказано ничего и медиа не поставлено. Это моё
                    # молчание целиком: доставлять нечего и продолжать неоткуда.
                    return _base_plan(
                        run_id, "not_resumable", status,
                        "терминальный текст чат-хода — заметка, а не сообщение: "
                        "рука ответа не звалась, доставлять нечего",
                        manifest=manifest, context=context,
                        diagnostics=(CHAT_NOTE_NOT_A_MESSAGE,),
                    )
                outbound = restore_outbound_descriptors(
                    checkpoint, run_id=run_id, allowed_roots=outbound_roots,
                    budget=budget,
                )
                return _base_plan(
                    run_id, "continue_checkpoint", status,
                    "терминальный текст чат-хода — заметка: продолжаем ТОТ ЖЕ ход "
                    "с последней точки, а не доставляем последнюю реплику",
                    manifest=manifest, context=context, auto_resume=True,
                    checkpoint=checkpoint, outbound=outbound,
                )
            checkpoint_control = _checkpoint_control(checkpoint)
            if private_closing and (checkpoint_control or _checkpoint_end_turn(checkpoint)):
                # The hourly tool loop exits immediately once a closing batch is
                # checkpointed. A later model output cannot certify that word.
                raise ResumeEvidenceError("terminal model output follows an unconsumed hourly closing word")
            if (not hourly_closing and _run_has_no_addressee_context(context) and checkpoint_control
                    and not outstanding):
                # Legacy self-directed windows may already contain her accepted closing
                # word in the latest exact checkpoint.  Their old run-wide outbound guard
                # belongs to an earlier draft and is irrelevant to that word; validating
                # it first turns durable done/wait/blocked into an endless recovery pause.
                # This plan does not execute a model or delivery.  The integration must
                # atomically claim the exact cursors before landing the checkpoint word.
                if checkpoint.get("outbound"):
                    raise ResumeEvidenceError(
                        "checkpointed work control coexists with outbound media")
                return _base_plan(
                    run_id, "checkpoint_control", status,
                    "land exact checkpointed work control before legacy outbound guard",
                    manifest=manifest, context=context, auto_resume=True,
                    checkpoint=checkpoint,
                    diagnostics=(str(checkpoint_control["action"]),),
                )
            guarded_ids = _guarded_media_ids(
                manager, run_id, events, output_row=latest_output,
                model_output=model_output, scope=context.scope,
                max_result_bytes=max_result_bytes,
                budget=budget,
            )
            if checkpoint is not None:
                media_checkpoint = (checkpoint if guarded_ids is None
                                    else _checkpoint_for_media_ids(checkpoint, guarded_ids))
                outbound = restore_outbound_descriptors(
                    media_checkpoint, run_id=run_id,
                    allowed_roots=outbound_roots, budget=budget,
                )
            elif guarded_ids:
                raise ResumeEvidenceError(
                    "outbound guard receipt has media but no durable checkpoint")
            return _base_plan(
                run_id, "authored_output", status,
                "terminal model output is durable and must be delivered without re-authoring",
                manifest=manifest, context=context, auto_resume=True,
                model_input=model_input, model_output=model_output,
                checkpoint=checkpoint, outbound=outbound,
            )

        checkpoint_outbound = (restore_outbound_descriptors(
            checkpoint, run_id=run_id, allowed_roots=outbound_roots,
            budget=budget,
        ) if checkpoint is not None else ())
        tool_calls, result_outbound = _tool_calls_for_output(
            manager, run_id, latest_output, model_output, events,
            model_input, outstanding,
            max_result_bytes=max_result_bytes, outbound_roots=outbound_roots,
            hourly_run=hourly_closing, case_run=case_run,
            budget=budget,
        )
        has_wrapped_refusal = any(call.closing_refused for call in tool_calls)
        if has_wrapped_refusal and (checkpoint_outbound or result_outbound
                                    or any(call.state != "completed" for call in tool_calls)):
            raise ResumeEvidenceError("wrapped refusal can only accompany a completed closing batch")
        checkpoint_covers_batch = checkpoint_seq > output_seq
        if checkpoint_covers_batch and outstanding:
            raise ResumeEvidenceError("post-response checkpoint has outstanding tools")
        closing_words = ()
        if hourly_closing and checkpoint_covers_batch and not consumed_wait_row:
            # Hélène writes a new checkpoint before the next provider request.
            # A crash in that gap can leave an already consumed wait behind it.
            # Validate the original closure against the WAL and carry forward
            # only the exact, already woken transcript, never another landing.
            waits = [row for row in events if output_seq < row["seq"] < checkpoint_seq
                     and row.get("kind") == "status_changed" and row.get("from_status") == "running"
                     and row.get("to_status") == "paused" and _her_word_wait(row) is not None]
            if waits:
                if len(waits) != 1:
                    raise ResumeEvidenceError("ambiguous hourly wait history")
                wait = waits[0]
                before = [row for row in checkpoints if output_seq < row["seq"] < wait["seq"]]
                if not before:
                    raise ResumeEvidenceError("missing hourly checkpoint before wait")
                original = _checkpoint_value(manager, run_id, before[-1],
                                             max_result_bytes=max_result_bytes, budget=budget)
                word = _checkpoint_control(original)
                woken = _checkpoint_after_her_word(original, _her_word_wait(wait), wait["at"], hourly=True)
                note = work_loop.woken_note(woken["work_loop"])
                prefix = original["messages"] + [{"role": "user", "content": [{"type": "text", "text": note}]}]
                state = checkpoint.get("work_loop") or {}
                if (not word or word.get("action") != "wait"
                        or word != wait.get("details", {}).get("task_control")
                        or not note or checkpoint["messages"][:len(prefix)] != prefix
                        or state.get("control") is not None or state.get("finished") is not False
                        or state.get("finish_note")
                        or any(checkpoint.get(k) != original.get(k) for k in ("iteration", "tools", "system"))
                        or any(row["seq"] > before[-1]["seq"] and row["kind"] in
                               {"tool_started", "tool_result", "hand_requested"} for row in events)):
                    raise ResumeEvidenceError("hourly wait does not match the pre-call checkpoint")
                checkpoint_for_proof = original
                consumed_wait_row = wait
        if private_closing:
            closing_words = _hourly_batch_closing_words(
                manager, run_id, output_seq,
                checkpoint_seq if checkpoint_covers_batch else pause_row["seq"],
                events, tool_calls,
                checkpoint=checkpoint_for_proof if checkpoint_covers_batch else None,
                max_result_bytes=max_result_bytes, budget=budget,
            )
            if case_run and closing_words:
                if checkpoint_outbound or result_outbound:
                    raise ResumeEvidenceError('case_closing_with_outbound')
                if any(name == 'task_control' and word['action'] != 'done' for name, word in closing_words):
                    raise ResumeEvidenceError('case_invalid_control')
        if checkpoint_covers_batch:
            outbound = _merge_result_outbound(
                checkpoint_outbound, result_outbound,
                checkpoint_includes_results=True,
            )
            if (private_closing and not outbound
                    and (_checkpoint_control(checkpoint) or _checkpoint_end_turn(checkpoint))):
                # Both closing hands persist their accepted state in the checkpoint.
                # Claim the exact cursor before landing it, without a model or hand.
                return _base_plan(
                    run_id, "checkpoint_control", status,
                    "case_closing" if case_run else "land the exact hourly closing word after process recovery",
                    manifest=manifest, context=context, auto_resume=True,
                    checkpoint=checkpoint,
                )
            if has_wrapped_refusal:
                # The original checkpoint was verified above. Continue only if
                # this batch's winning wait is the exact word already landed.
                control = _checkpoint_control(checkpoint_for_proof)
                landed = (consumed_wait_row or {}).get("details", {}).get("task_control")
                if (not control or control.get("action") != "wait" or landed != control
                        or consumed_wait_row.get("from_status") != "running"):
                    raise ResumeEvidenceError("wrapped refusal has no checkpointed closing word to land")
            return _base_plan(
                run_id, "continue_checkpoint", status,
                "latest checkpoint includes the persisted tool response batch",
                manifest=manifest, context=context, auto_resume=True,
                model_input=model_input, model_output=model_output,
                checkpoint=checkpoint, outbound=outbound, tool_calls=tool_calls,
            )

        outbound = _merge_result_outbound(
            checkpoint_outbound, result_outbound,
            checkpoint_includes_results=False,
        )
        unsafe = [item.call_id for item in tool_calls
                  if item.state == "outstanding" and (
                      not item.replayable or (item.name == "end_turn" and work_closing.linked(context)))]
        if unsafe:
            return _base_plan(
                run_id, "in_doubt", status,
                "uncheckpointed model response has non-idempotent outstanding effects",
                manifest=manifest, context=context,
                model_input=model_input, model_output=model_output,
                checkpoint=checkpoint, outbound=outbound, tool_calls=tool_calls,
                diagnostics=tuple(unsafe),
            )
        return _base_plan(
            run_id, "replay_model_tool_response", status,
            "replay exact persisted model blocks; only marked outstanding calls may re-execute",
            manifest=manifest, context=context, auto_resume=True,
            model_input=model_input, model_output=model_output,
            checkpoint=checkpoint, outbound=outbound, tool_calls=tool_calls,
            closing_words=closing_words if not outbound else (),
        )
    except ResumeEvidenceError as exc:
        return _base_plan(
            run_id, "blocked", str(manifest.get("status") or "unknown"),
            f"resume evidence rejected: {exc}", manifest=manifest, context=context,
            diagnostics=(type(exc).__name__,),
        )
    except Exception as exc:
        # A strict planner cannot turn an unreadable WAL/result into permission
        # to execute.  Preserve the failure as a blocked plan for owner audit.
        return _base_plan(
            run_id, "blocked", str(manifest.get("status") or "unknown"),
            f"resume evidence unreadable: {type(exc).__name__}: {exc}",
            manifest=manifest, context=context,
            diagnostics=(type(exc).__name__,),
        )


__all__ = [
    "CHAT_NOTE_NOT_A_MESSAGE",
    "CHECKPOINT_SCHEMA",
    "CHECKPOINT_SCHEMA_V2",
    "DEFAULT_MAX_EVIDENCE_BYTES",
    "DEFAULT_MAX_EVENTS",
    "DEFAULT_MAX_PLANNING_SECONDS",
    "OutboundDescriptor",
    "PLAN_SCHEMA",
    "ResumeEvidenceError",
    "ResumePlan",
    "ToolCallResume",
    "plan_resume",
    "read_full_json_result",
    "read_full_result_bytes",
    "restore_outbound_descriptors",
    "text_is_a_note",
]
