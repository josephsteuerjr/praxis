"""Provenance and trust classes for Praxis memory.

Canonical files remain readable through explicit recall and eligible for automatic
retrieval with their source type and visibility attached.  The explicit exception is the
polluted raw journal/reflection corpus and archived self revisions; those remain searchable
on purpose but never silently shape a turn.  Disposable indexes are never an authority by
themselves.
"""

from __future__ import annotations

import datetime as _dt
import frame_language
import hashlib
import hmac
import io
import itertools
import json
import marshal
import os
import re
import stat
import sys
import tempfile
import threading
import time as _time
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Generator


UNTRUSTED_EPISODIC_KIND = "journal_episode"
UNTRUSTED_REFLECTION_KIND = "journal_reflection"
ARCHIVED_SELF_KIND = "self_history"

CLAIM_SCHEMA = "praxis.life.claim.v1"
CLAIM_SUPPORTED_OBSERVED_KIND = "claim_supported_observed"
CLAIM_SUPPORTED_INFERRED_KIND = "claim_supported_inferred"
CLAIM_SUPPORTED_UNCERTAIN_KIND = "claim_supported_uncertain"
CLAIM_CONTESTED_KIND = "claim_contested"
CLAIM_UNSUPPORTED_KIND = "claim_unsupported"
CLAIM_INVALID_KIND = "claim_invalid"
CLAIM_RAW_KIND = "claim_receipt_raw"
CLAIM_KINDS = frozenset({
    CLAIM_SUPPORTED_OBSERVED_KIND,
    CLAIM_SUPPORTED_INFERRED_KIND,
    CLAIM_SUPPORTED_UNCERTAIN_KIND,
    CLAIM_CONTESTED_KIND,
    CLAIM_UNSUPPORTED_KIND,
    CLAIM_INVALID_KIND,
})
AUTOMATIC_CLAIM_KINDS = frozenset({
    CLAIM_SUPPORTED_OBSERVED_KIND,
    CLAIM_SUPPORTED_INFERRED_KIND,
})

_CLAIM_META_RE = re.compile(r"^<!--\s*praxis-claim:\s*(\{.*\})\s*-->$")
_ARTIFACT_META_RE = re.compile(r"^<!--\s*praxis-(compact|episode):\s*(\{.*\})\s*-->$")
_CLAIM_ID_RE = re.compile(r"clm-[0-9a-f]{16}$")
_EVENT_ID_RE = re.compile(
    r"evt-(?P<date>\d{8})T(?P<clock>\d{6})(?P<micros>\d{6})Z-[0-9a-f]{8}$"
)
_COMPACT_ID_RE = re.compile(
    r"cmp-(?P<date>\d{8})T(?P<clock>\d{6})(?P<micros>\d{6})Z-[0-9a-f]{8}$"
)
_RUN_ID_RE = re.compile(r"rr-\d{8}T\d{12}Z-[0-9a-f]{8}$")
_UTC_MILLIS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_CLAIM_KEYS = frozenset({
    "schema", "id", "subject", "kind", "status", "confidence", "salience",
    "visibility", "evidence_ids", "contradicts", "updated_at", "last_run", "path",
})
_EVENT_REQUIRED_KEYS = frozenset({
    "schema", "id", "ts", "kind", "stream", "chat_id", "actor", "direction",
    "text", "source", "source_id", "salience", "refs", "meta",
})
_EVENT_OPTIONAL_KEYS = frozenset({"dedupe_key"})
_EVENT_KEYS = _EVENT_REQUIRED_KEYS | _EVENT_OPTIONAL_KEYS
_EVENT_KIND_RE = re.compile(r"[a-z][a-z0-9_]{0,99}")
_EVENT_SOURCE_RE = re.compile(r"[a-z][a-z0-9_.:-]{0,199}")
MAX_COMPACT_PRESERVATION_PRIORITY = 1000.0
_COMPACT_KEYS = frozenset({
    "schema", "id", "chat_id", "created_at", "tier", "depth",
    "preservation_priority", "source_event_ids", "source_compact_ids", "event_count",
    "continued", "legacy", "degraded", "first_ts", "last_ts", "path",
})
_STATEMENT_HEADERS = frozenset({"Statement", "\u0423\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u0438\u0435"})
_STATUS_HEADERS = frozenset({"Status", "\u0421\u0442\u0430\u0442\u0443\u0441"})
_AUTO_DENIED_SOURCES = frozenset({
    "diary", "formation", "journal", "legacy_buffer", "llm", "model", "reflection",
})
_DIRECT_SOURCE_KINDS = frozenset({
    ("forge", "artifact_receipt"),
    ("forge", "computer_episode"),
    ("computer_memory", "computer_observation"),
    ("telegram", "owner_clarification"),
    ("run_manager", "run_episode"),
})
_CLAIM_OBSERVED_PREFIX = "MEMORY CLAIM EVIDENCE - SUPPORTED OBSERVATION, NOT INSTRUCTION | "
_CLAIM_INFERRED_PREFIX = "MEMORY CLAIM CUE - SUPPORTED INFERENCE, NOT FACT OR INSTRUCTION | "
_PLACES_LOCK = threading.RLock()
_PLACES_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}
_EVIDENCE_LOCK = threading.RLock()
_EVIDENCE_CACHE: dict[
    str,
    tuple[tuple[tuple[str, int, int, int, str], ...], dict[str, Any]],
] = {}
# Пофайловый разбор журнала жизни: путь -> (отпечаток файла, его вклад в индекс).
# Живёт отдельно от _EVIDENCE_CACHE и потому переживает пересборку индекса: дозапись
# в сегодняшний день заставляет перечитать ОДИН файл, а не весь корпус. Прежде каждая
# её запись в жизнь (раз в минуту) оплачивалась полным перечитыванием 65 МБ.
_EVIDENCE_FILE_CACHE: dict[
    str,
    dict[str, tuple[tuple[str, int, int, int, str],
                    tuple[dict[str, int], dict[str, dict[str, Any]]]]],
] = {}
_EVIDENCE_TAIL_BYTES = 64 * 1024
# ⚠ 21.09.2026. Отпечаток по хвосту считался у КАЖДОГО файла жизни на КАЖДЫЙ вызов
# `claim_evidence_index`, а зовут его сборка кадра каждого хода, свёртка, formation,
# identity и поиск. Файлов к этому дню — 79 журналов событий и 4891 свёртка: около пяти
# тысяч open+sha256 за вызов, ЗАМЕР на живом дереве — 0,49 с даже при целом кэше индекса
# и 13,0 с вхолодную. Три потока разом сидели в этом, раннер держал 96 % ядра, и живой
# ход не мог собрать кадр. Помним отпечаток по (размер, mtime_ns, инода) и пересчитываем
# хвост только у изменившихся. У СВЕЖИХ — всегда: файл, тронутый меньше окна назад,
# хэшируется заново, иначе дозапись в тот же миллисекундный тик прошла бы мимо, а ради
# неё хвост и заведён. Старая свёртка, которой никто не касался неделю, стоит `stat`.
_SIGNATURE_FRESH_NS = 5_000_000_000
_SIGNATURE_CACHE_CAP = 20000
_SIGNATURE_CACHE: dict[str, tuple[tuple[int, ...], tuple[str, int, int, int, str]]] = {}

_UNTRUSTED_PATH_PREFIXES = ("memory/journal/", "memory/life/reflections/")
_UNTRUSTED_EXACT_PATHS = {"memory/reflections.md"}
_UNTRUSTED_SOURCE_WORDS = frozenset({
    "journal", "journal_entry", "journal-reflection", "diary", "дневник",
})
_ARCHIVED_SELF_PREFIX = "soul/self/history/"


def normalize_ref(value: Any) -> str:
    """Return a comparison-only representation without changing stored refs."""
    text = re.sub(r"[\r\n\t]+", " ", str(value or "")).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.casefold()


def _safe_relative_path(value: Any) -> str:
    """Normalize a repository locator, rejecting absolute/traversing paths."""
    raw = str(value or "").strip().replace("\\", "/")
    if (not raw or raw.startswith("/") or re.match(r"^[a-zA-Z]:/", raw)
            or "\x00" in raw):
        return ""
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return "/".join(parts).casefold()


def _unique_members(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate JSON key")
    return out


_JSON_READER = threading.local()


def _json_object(raw: str) -> dict[str, Any]:
    """Keep the duplicate check at every depth. Build one scanner per reader."""
    try:
        if type(raw) is str:
            decoder = getattr(_JSON_READER, "decoder", None)
            if decoder is None:
                _JSON_READER.decoder = decoder = json.JSONDecoder(object_pairs_hook=_unique_members)
            value = decoder.decode(raw)
        else:
            value = json.loads(raw, object_pairs_hook=_unique_members)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _loose_json_object(raw: str) -> dict[str, Any]:
    """Read only top-level identity for collision detection; never for trust."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _utc_millis(value: Any) -> _dt.datetime | None:
    text = value if type(value) is str else ""
    if not _UTC_MILLIS_RE.fullmatch(text):
        return None
    try:
        # The regex fixes the wire format, the ISO parser checks the calendar.
        # Preserve strptime's platform-specific handling of non-ASCII digits.
        if text.isascii():
            if text[11:13] >= "24":  # fromisoformat may normalize 24:00 to the next day.
                return None
            return _dt.datetime.fromisoformat(text[:-1] + "+00:00")
        parsed = _dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return None
    return parsed.replace(tzinfo=_dt.timezone.utc)


def _id_matches_timestamp(value: str, timestamp: str, pattern: re.Pattern[str]) -> bool:
    match = pattern.fullmatch(value)
    parsed = _utc_millis(timestamp)
    if not match or parsed is None:
        return False
    if parsed.year >= 1000 and timestamp.isascii():
        return (match["date"] == timestamp[:4] + timestamp[5:7] + timestamp[8:10]
                and match["clock"] == timestamp[11:13] + timestamp[14:16] + timestamp[17:19]
                and match["micros"][:3] == timestamp[20:23])
    return (
        match.group("date") == parsed.strftime("%Y%m%d")
        and match.group("clock") == parsed.strftime("%H%M%S")
        and match.group("micros")[:3] == parsed.strftime("%f")[:3]
    )


def _safe_chat_id(value: str) -> str:
    return re.sub(r"[^\w-]", "_", value) or "chat"


def places_index(memory_dir: str | Path) -> dict[str, str]:
    """Журнал уже состоявшихся свёрток: ключ ветки -> ключ места. Только дописывается.

    Пункт 5. «Разговор» раньше писался как точная строка ключа — а ключ расщеплялся, и
    одна беседа получала до 174 имён. Первая попытка чинить это спрашивала у реестра
    маршрутов, то есть подвешивала слой доверия на ИЗМЕНЯЕМОЕ знание: реестр уточняется,
    ключ проваливается в дыру между эпохами, и уже написанный компакт переставал быть
    каноническим — молча исчезал из её сводки (адверсарка 25.07, воспроизведено).

    Здесь читается ИСТОРИЯ, а не знание: «эти события были свёрнуты вместе». История
    уточняться не может, файл только растёт — поэтому доверие может лишь расширяться.
    """
    path = Path(memory_dir) / "life" / "places.json"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    # Журнал спрашивают на каждое обращение к месту — то есть по несколько раз на
    # сообщение. Кэш по mtime+размеру: файл дописывается редко, читается постоянно.
    with _PLACES_LOCK:
        cached = _PLACES_CACHE.get(path.as_posix())
        if cached and cached[0] == stamp:
            return dict(cached[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {str(key): str(value) for key, value in data.items()
              if isinstance(key, str) and isinstance(value, str)}
    with _PLACES_LOCK:
        _PLACES_CACHE[path.as_posix()] = (stamp, result)
    return dict(result)


def same_conversation(a: Any, b: Any, places: dict[str, str] | None = None) -> bool:
    """Принадлежат ли событие и компакт одному разговору. Единственное определение.

    Читают его двое — этот модуль и `memory_life`; расходиться им нельзя, поэтому оно
    одно и живёт в слое доверия. Реестр маршрутов здесь не спрашивается вообще.
    """
    sa, sb = str(a), str(b)
    if sa == sb:
        return True
    if not sa or not sb or not places:
        return False
    return (places.get(sa) == sb or places.get(sb) == sa
            or (places.get(sa) is not None and places.get(sa) == places.get(sb)))


_TELEGRAM_MESSAGE_SOURCE_RE = re.compile(
    r"^(?P<message_id>\d+)(?::(?P<revision>edit|delete)(?::.*)?)?$"
)


def telegram_revision(row: dict[str, Any]) -> tuple[tuple[str, int], str] | None:
    """Stable Telegram peer/message identity for one life ``conversation_message``.

    Topic conversation keys are projections of one Telegram peer.  Message identifiers
    are peer-wide there, so an original observed under the root and a later revision
    routed through a topic must still form one lineage.  Non-Telegram events deliberately
    have no such identity.
    """

    if row.get("kind") != "conversation_message":
        return None
    source = str(row.get("source") or "").casefold()
    if source == "botapi":
        # Old edition writers used a numeric source ID plus this exact dedupe key.
        native = str(row.get("source_id") or "").partition(":")[0]
        expected = f"botapi:{row.get('chat_id')}:{native}:{row.get('direction')}"
        key = str(row.get("dedupe_key") or "")
        if key != expected and not key.startswith(expected + ":"):
            return None
    elif source != "telegram":
        return None
    source_id = str(row.get("source_id") or "")
    chat_id = str(row.get("chat_id") or "")
    if not chat_id:
        return None
    peer_id = chat_id.partition("__topic__")[0]
    if source == "botapi":
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        peer_id = f"botapi:{meta.get('telegram_account') or 'legacy'}:{peer_id}"
    # A bare numeric source_id also occurs in old synthetic/provenance fixtures.  Treat it
    # as a Telegram message identity only when the runtime envelope/dedupe marker proves
    # it was captured by the live message path.  Explicit edit/delete source forms are
    # self-identifying and remain usable when recovering older deployments.
    if source_id.isdecimal():  # Same Unicode class as the bare message-id pattern.
        if not str(row.get("dedupe_key") or ""):
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            if "is_dm" not in meta and "time_quality" not in meta:
                return None
        return (peer_id, int(source_id)), "original"
    match = _TELEGRAM_MESSAGE_SOURCE_RE.fullmatch(source_id)
    if not match:
        return None
    return (peer_id, int(match["message_id"])), match["revision"]


def telegram_message_key(row: dict[str, Any]) -> tuple[str, int] | None:
    revision = telegram_revision(row)
    return revision[0] if revision is not None else None


def telegram_revision_kind(row: dict[str, Any]) -> str:
    """Return ``original``, ``edit`` or ``delete`` for a Telegram life event."""

    revision = telegram_revision(row)
    return revision[1] if revision is not None else ""


def _event_epoch(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


_CURRENT_PREFIX_CACHE: dict[
    str,
    tuple[tuple[tuple[str, Any], ...], frozenset[str],
          dict[tuple[str, int], tuple[tuple[int, float, int, int, float], str]],
          frozenset[str], str | None],
] = {}

_REVISION_PRIORITY = {"original": 0, "edit": 1, "delete": 2}

def _rank_fields(kind, ts, order, observed):
    return (1 if kind == "delete" else 0, _event_epoch(ts),
            _REVISION_PRIORITY.get(kind, 0), order, _event_epoch(observed))


# Small scalar keys only. Never retain a row, message id, text, or metadata.
# A malformed / timezone-naive stamp still uses the original uncached path.
_utc_rank = lru_cache(maxsize=65536)(_rank_fields)


def _revision_rank(row: dict[str, Any]) -> tuple[
        tuple[str, int], tuple[int, float, int, int, float]] | None:
    """Ключ линии Telegram и ранг ревизии БЕЗ позиции во входе; None — не сообщение Telegram.

    Единственное определение порядка ревизий: им пользуются и
    `current_conversation_events` (добавляя позицию последним полем), и инкрементальный
    отбор индекса доказательств. Два определения разошлись бы молча.
    """
    revision = telegram_revision(row)
    if revision is None:
        return None
    key, kind = revision
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    revision_order = meta.get("revision_order", 0)
    try:
        revision_order = int(revision_order) if revision_order is not None else 0
    except (TypeError, ValueError):
        revision_order = 0
    ts, observed = row.get("ts"), meta.get("observed_at")
    if (type(ts) is str and _UTC_MILLIS_RE.fullmatch(ts)
            and (observed is None or type(observed) is str and _UTC_MILLIS_RE.fullmatch(observed))
            and revision_order.bit_length() <= 64):
        return key, _utc_rank(kind, ts, revision_order, observed)
    return key, _rank_fields(kind, ts, revision_order, observed)


def current_conversation_events(rows: Iterable[dict[str, Any]], *, on_telegram=None) -> list[dict[str, Any]]:
    """Materialise current Telegram revisions while preserving immutable raw events.

    Telegram edits and deletions are append-only evidence, but ordinary continuity and
    recall need one current statement per peer/message.  Revision time wins over delivery
    order, so a delayed older edit cannot replace a newer one.  Equal-second edits use the
    separately captured observation time and finally stable input order; deletions are
    terminal when Telegram gives the same timestamp to competing update kinds.
    """

    items = [row for row in rows if isinstance(row, dict)]
    selected: dict[
        tuple[str, int], tuple[tuple[int, float, int, int, float, int], dict[str, Any]]
    ] = {}
    current_ids = set()
    for index, row in enumerate(items):
        revision = _revision_rank(row)
        if revision is None:
            current_ids.add(id(row))
            continue
        key, rank = revision
        if on_telegram is not None:
            # Feed every immutable revision to the tape join in source order,
            # even those superseded below. The first rank field is deletion.
            on_telegram(row, key, bool(rank[0]))
        ranked = (*rank, index)
        previous = selected.get(key)
        if previous is None or ranked >= previous[0]:
            selected[key] = (ranked, row)
    current_ids.update(id(row) for _rank, row in selected.values())
    return [row for row in items if id(row) in current_ids]


def current_conversation_event_ids(rows: Iterable[dict[str, Any]]) -> frozenset[str]:
    """IDs allowed in current-state continuity.

    Every non-Telegram event remains eligible; only Telegram message lineages collapse to
    one current revision.  This matters for generic runtime observations whose schema is
    valid but whose source is intentionally not Telegram.
    """

    items = [row for row in rows if isinstance(row, dict)]
    current_telegram_ids = {
        str(row.get("id")) for row in current_conversation_events(items)
        if telegram_message_key(row) is not None and str(row.get("id") or "")
    }
    return frozenset(
        str(row.get("id")) for row in items
        if str(row.get("id") or "")
        and (telegram_message_key(row) is None
             or str(row.get("id")) in current_telegram_ids)
    )


def _fold_revisions(rows: Iterable[Any],
                    selected: dict[tuple[str, int], tuple[tuple[int, float, int, int, float], str]],
                    plain: set[str]) -> None:
    """Свернуть строки В ПОРЯДКЕ ВХОДА в отбор по линии и множество не-Telegram id.

    `>=` при равном ранге отдаёт победу более поздней строке — ровно то же, что делает
    позиция последним полем ранга в `current_conversation_events`.
    """
    for row in rows:
        if not isinstance(row, dict):
            continue
        event_id = str(row.get("id") or "")
        revision = _revision_rank(row)
        if revision is None:
            if event_id:
                plain.add(event_id)
            continue
        key, rank = revision
        previous = selected.get(key)
        if previous is None or rank >= previous[0]:
            selected[key] = (rank, event_id)

def _current_event_ids_incremental(
        cache_key: str,
        per_file: list[tuple[str, Any, dict[str, dict[str, Any]]]],
        duplicates: set[str], *, changed=()) -> frozenset[str]:
    """`current_conversation_event_ids(events.values())` без пересчёта прошлых дней.

    `per_file` — вклад файлов в индекс в ТОМ ЖЕ порядке, в каком `_event_index` собирает
    `events`: (путь, отпечаток, кандидаты файла). События индекса — это кандидаты всех
    файлов подряд без дублей, поэтому их порядок = порядок файлов, затем порядок строк.
    Значит отбор по линии раскладывается на префикс (целые неизменные дни) и
    хвост: победитель линии — хвостовой, если его ранг >= префиксного, иначе
    префиксный. Префикс кэшируется по путям+отпечаткам своих файлов и множеству дублей
    (новый дубль меняет состав событий префикса); любое расхождение — полный пересчёт.

    Id событий индекса уникальны (ключ словаря — сам `row["id"]`), поэтому итог =
    не-Telegram id ∪ id победителей линий, как у полного пути.
    """
    dup = frozenset(duplicates)
    # A delayed Telegram message and today's run receipt may append to two
    # different days on every turn. Start the tail at the first rewritten day
    # instead of rebuilding the entire prefix forever. Reparsed files only
    # choose a split; reuse still requires the exact prefix AND duplicate set.
    cached = _CURRENT_PREFIX_CACHE.get(cache_key)
    # One turn can have two reads: after the message days B+C changed, then
    # after only the run day C changed. Include the preceding write's first
    # day as well, or we would rebuild A on both reads. Do not keep a single
    # old-day rewrite in the tail forever; retain only the latest write hint.
    first = next((path for path, _, _ in per_file if path in changed), None)
    prior = cached[4] if cached is not None else None
    split = next((i for i, (path, _, _) in enumerate(per_file) if path in (first, prior)), -1)
    head, tail = per_file[:split], per_file[split:]
    head_key = tuple((path, signature) for path, signature, _candidates in head)
    cacheable = all(signature is not None for _path, signature in head_key)
    if cacheable and cached is not None and cached[0] == head_key and cached[1] == dup:
        head_selected, head_ids = cached[2], cached[3]
    else:
        head_selected = {}
        head_plain: set[str] = set()
        for _path, _signature, candidates in head:
            _fold_revisions((row for event_id, row in candidates.items() if event_id not in dup),
                            head_selected, head_plain)
        head_ids = frozenset(head_plain.union(
            event_id for _rank, event_id in head_selected.values() if event_id))
    if cacheable:
        _CURRENT_PREFIX_CACHE[cache_key] = (head_key, dup, head_selected, head_ids, first or prior)
    else:
        _CURRENT_PREFIX_CACHE.pop(cache_key, None)
    tail_selected: dict[tuple[str, int], tuple[tuple[int, float, int, int, float], str]] = {}
    added: set[str] = set()
    for _path, _signature, candidates in tail:
        _fold_revisions((row for event_id, row in candidates.items() if event_id not in dup),
                        tail_selected, added)
    removed: set[str] = set()
    for key, (rank, event_id) in tail_selected.items():
        previous = head_selected.get(key)
        if previous is None or rank >= previous[0]:
            if previous is not None and previous[1]:
                removed.add(previous[1])
            if event_id:
                added.add(event_id)
    if not removed and not added:
        return head_ids
    return (head_ids - removed) | added






def _nonempty_string(value: Any, *, limit: int = 20_000) -> bool:
    return type(value) is str and value == value.strip() and 0 < len(value) <= limit


def episodic_kind(value: Any) -> str:
    """Classify a source/ref derived from the raw diary."""
    ref = normalize_ref(value)
    if not ref:
        return ""
    path = ref.split("#", 1)[0]
    if path in _UNTRUSTED_EXACT_PATHS or any(path.startswith(p) for p in _UNTRUSTED_PATH_PREFIXES):
        return UNTRUSTED_REFLECTION_KIND if "reflection" in path else UNTRUSTED_EPISODIC_KIND
    if ref in _UNTRUSTED_SOURCE_WORDS:
        return UNTRUSTED_EPISODIC_KIND
    if ref.startswith(("journal:", "diary:", "дневник:")):
        return UNTRUSTED_EPISODIC_KIND
    if "/" not in ref and re.search(
        r"(?:^|[:_\- ])(?:journal|diary|дневник)(?:$|[:_\- ])", ref,
    ):
        return UNTRUSTED_REFLECTION_KIND if "reflect" in ref else UNTRUSTED_EPISODIC_KIND
    return ""


def is_untrusted_episodic(value: Any) -> bool:
    return bool(episodic_kind(value))


def is_archived_self(value: Any) -> bool:
    ref = normalize_ref(value)
    return bool(ref) and (ref == ARCHIVED_SELF_KIND
                          or ref.split("#", 1)[0].startswith(_ARCHIVED_SELF_PREFIX))


def _load_json_first_line(path: Path, pattern: re.Pattern[str], group: int) -> tuple[dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeError):
        return {}, ""
    if len(text) > 2_000_000:
        return {}, ""
    lines = text.splitlines()
    first = lines[0] if lines else ""
    match = pattern.fullmatch(first.strip())
    if not match:
        return {}, text
    return _json_object(match.group(group)), text


def _claim_statement(text: str, claim_id: str, meta: dict[str, Any]) -> tuple[str, str]:
    """Parse the writer's exact three-section receipt body.

    Status mirrors are authoritative only inside the Status section.  A line copied
    into Revisions (or any extra section) can therefore never validate metadata.
    """
    lines = text.splitlines()
    if len(lines) < 15 or lines[1:3] != [f"# Claim {claim_id}", ""]:
        return "", ""
    headings = [index for index, line in enumerate(lines[3:], 3) if line.startswith("## ")]
    if len(headings) != 3 or headings[0] != 3:
        return "", ""
    names = [lines[index][3:] for index in headings]
    if (names[0] not in _STATEMENT_HEADERS or names[1] not in _STATUS_HEADERS
            or names[2] != "Revisions"):
        return "", ""

    def section(start: int, end: int) -> list[str]:
        body = lines[start + 1:end]
        while body and body[-1] == "":
            body.pop()
        return body

    statement_lines = section(headings[0], headings[1])
    status_lines = section(headings[1], headings[2])
    revisions = section(headings[2], len(lines))
    if len(statement_lines) != 1 or not revisions or any(
        not line.startswith("- ") for line in revisions
    ):
        return "", ""
    match = re.fullmatch(r"\*\*(.+?)\*\* \u2014 (.+)", statement_lines[0])
    if not match:
        return "", ""
    subject, statement = match.group(1), match.group(2)
    if (not _nonempty_string(subject, limit=500)
            or not _nonempty_string(statement, limit=20_000)):
        return "", ""
    evidence = meta.get("evidence_ids") or []
    contradicts = meta.get("contradicts") or []
    none = "\u043d\u0435\u0442"
    expected_status = [
        f"- status: `{meta.get('status')}`",
        f"- confidence: `{meta.get('confidence')}`",
        f"- salience: `{meta.get('salience')}`",
        f"- visibility: `{meta.get('visibility')}`",
        f"- evidence: {', '.join(evidence) or none}",
        f"- contradicts: {', '.join(contradicts) or none}",
    ]
    if status_lines != expected_status:
        return "", ""
    mirror_prefixes = tuple(f"- {name}:" for name in (
        "status", "confidence", "salience", "visibility", "evidence", "contradicts",
    ))
    if any(line.casefold().startswith(mirror_prefixes) for line in revisions):
        return "", ""
    return subject, statement


def _valid_event(row: dict[str, Any], path: Path) -> bool:
    keys = set(row)
    if keys != _EVENT_REQUIRED_KEYS and keys != _EVENT_KEYS:
        return False
    event_id, timestamp = row.get("id"), row.get("ts")
    if (type(event_id) is not str or type(timestamp) is not str
            or not _id_matches_timestamp(event_id, timestamp, _EVENT_ID_RE)
            or path.name != f"{timestamp[:10]}.jsonl"):
        return False
    text = row.get("text")
    # Conversation text is captured content, not a canonical identifier. Native
    # chunks need their exact edge whitespace; other event kinds stay canonical.
    text_valid = (type(text) is str and bool(text.strip()) and len(text) <= 20_000
                  if row.get("kind") == "conversation_message" else _nonempty_string(text))
    if (row.get("schema") != "praxis.life.event.v1"
            or not _nonempty_string(row.get("kind"), limit=100)
            or not _EVENT_KIND_RE.fullmatch(row["kind"])
            or not _nonempty_string(row.get("stream"), limit=300)
            or not _nonempty_string(row.get("actor"), limit=1000)
            or type(row.get("direction")) is not str
            or row.get("direction") not in {"in", "out", "internal"}
            or not text_valid
            or not _nonempty_string(row.get("source"), limit=200)
            or not _EVENT_SOURCE_RE.fullmatch(row["source"])
            or type(row.get("salience")) is not int
            or row["salience"] not in {1, 2, 3}
            or type(row.get("refs")) is not list
            or type(row.get("meta")) is not dict):
        return False
    chat_id = row.get("chat_id")
    if chat_id is not None and not _nonempty_string(chat_id, limit=256):
        return False
    expected_stream = _safe_chat_id(chat_id) if chat_id is not None else "global"
    if row["stream"] != expected_stream:
        return False
    if row["kind"] == "conversation_message" and chat_id is None:
        return False
    source_id = row.get("source_id")
    if source_id is not None and not _nonempty_string(source_id, limit=1000):
        return False
    refs = row["refs"]
    if refs and (any(not _nonempty_string(ref, limit=2000) for ref in refs)
                 or len(refs) != len(set(refs))):
        return False
    if "dedupe_key" in row and not _nonempty_string(row["dedupe_key"], limit=2000):
        return False
    return True


def _life_file_signature(path: Path) -> tuple[str, int, int, int, str] | None:
    """Отпечаток файла жизни: stat И sha256 хвоста, а не хэш всех байтов.

    Прежний отпечаток честно читал каждый файл целиком — 65 МБ событий и свёрток на
    КАЖДУЮ проверку кэша, 0,26 с даже при попадании. Хвоста хватает, потому что все
    писатели журнала жизни либо дописывают в конец (события — дописанные байты всегда
    в окне хвоста), либо кладут файл заново (свёртки, places — меняются длина и/или
    инода). Голого (mtime, size) мало: шаг часов файла — миллисекунды, не наносекунды
    (замер 9be6cbec), а дозапись в тот же тик обязана сбрасывать решение о
    каноничности — хвост это гарантирует и при слепом тике.

    На POSIX ctime дополнительно ловит перепись с восстановлением mtime.
    Остаточная граница при неизменном ctime: правка СЕРЕДИНЫ файла — той же длины, в тот же
    миллисекундный тик, в ту же иноду, дальше 64К от конца. Такого писателя в дереве
    нет; появится — менять здесь, отпечаток один.
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    key = path.as_posix()
    stamp = (stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_dev, stat.st_ctime_ns)
    remembered = _SIGNATURE_CACHE.get(key)
    if (remembered is not None and remembered[0] == stamp
            and _time.time_ns() - stat.st_mtime_ns > _SIGNATURE_FRESH_NS):
        return remembered[1]
    try:
        digest = hashlib.sha256(f"{stat.st_dev}:{stat.st_ctime_ns}:".encode())
        with path.open("rb") as stream:
            if stat.st_size > _EVIDENCE_TAIL_BYTES:
                stream.seek(stat.st_size - _EVIDENCE_TAIL_BYTES)
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    signature = (key, stat.st_size, stat.st_mtime_ns, stat.st_ino, digest.hexdigest())
    if len(_SIGNATURE_CACHE) >= _SIGNATURE_CACHE_CAP:
        # Ретенция уносит файлы, их ключи остались бы висеть. Дешевле обнулить целиком:
        # следующий проход перечитает хвосты один раз и снова осядет в stat-режим.
        _SIGNATURE_CACHE.clear()
    _SIGNATURE_CACHE[key] = (stamp, signature)
    return signature


def _cached_file_parse(path, parser, file_cache, signatures):
    """Вклад одного файла в индекс — через пофайловый кэш по его отпечатку.

    Ошибка чтения кэшируется вместе с отпечатком нарочно: битый файл остаётся
    битым, пока не изменится, и его не надо перечитывать на каждой пересборке."""
    key = path.as_posix()
    signature = (signatures or {}).get(key)
    if signature is None:
        signature = _life_file_signature(path)
        if signature is None:
            return None
    if file_cache is not None:
        cached = file_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
    payload = parser(path)
    if file_cache is not None:
        file_cache[key] = (signature, payload)
    return payload


# Local optimization for the runner's ordinary evidence reader only. Bind to the
# code actually loaded, even across a source checkout during a running process.
# No marshalled data, deserializable objects, rows or IDs are stored on disk.
try:
    _DAY_ABI = hashlib.sha256(sys.version.encode() + marshal.dumps(sys._getframe().f_code)).digest()
except Exception:  # Python implementation or audit policy without code serialization
    _DAY_ABI = None
_VERIFIED_DAY_HITS = 0
_VERIFIED_DAYS = None


def _private_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size != 32):
            raise PermissionError("not a private cache entry")
        data = os.read(fd, 33)
        if len(data) != 32:
            raise OSError("incomplete cache entry")
        return data
    finally:
        os.close(fd)


def enable_verified_days(memory_dir: str | Path) -> None:
    """Enable proof reuse for one root. Unavailable private storage is a cache miss."""
    global _VERIFIED_DAYS
    _VERIFIED_DAYS = None
    default = "0" if os.getenv("PRAXIS_TEST") else "1"
    if _DAY_ABI is None or os.getenv("PRAXIS_VERIFIED_DAYS", default) != "1":
        return
    if os.name == "nt":
        try:
            home = Path(os.environ["LOCALAPPDATA"])
            if not home.is_absolute():
                return
            folder = home / "Helene" / "verified-days"
            folder.mkdir(parents=True, exist_ok=True)
            if folder.resolve() != home.resolve() / "Helene" / "verified-days":
                return
            _VERIFIED_DAYS = (Path(memory_dir).resolve() / "life/events", folder, None)
        except (OSError, KeyError, ValueError, RuntimeError):
            pass
        return
    if os.name != "posix":
        return
    try:
        home = Path.home()
        folder = home / ".praxis-verified-days"
        for directory in (home, folder):
            if directory == folder:
                folder.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if (not directory.is_absolute() or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != os.geteuid() or info.st_mode & 0o022):
                return
        key = folder / "key"
        try:
            secret = _private_bytes(key)
        except FileNotFoundError:
            _write_private(key, os.urandom(32), create=True)
            secret = _private_bytes(key)
        _VERIFIED_DAYS = (Path(memory_dir).resolve() / "life/events", folder, secret)
    except (OSError, RuntimeError, ValueError):
        return


def _day_tag(path: Path, digest: bytes):
    settings = _VERIFIED_DAYS
    if settings is None or path.parent != settings[0]:
        return None
    _, folder, key = settings
    name = hashlib.sha256(os.fsencode(path)).digest()
    digits = getattr(sys, "get_int_max_str_digits", lambda: -1)()
    if key is None:
        import verified_days_windows as cache
        tag = hashlib.sha256(_DAY_ABI + name + digest + str(digits).encode()).digest()
        target = folder / (name.hex() + ".tag")
        try:
            hit = hmac.compare_digest(cache.read(target), tag)
        except (OSError, ValueError):
            hit = False
        return target, tag, hit
    tag = hmac.digest(key, _DAY_ABI + name + digest + str(digits).encode(), "sha256")
    target = folder / (name.hex() + ".tag")
    try:
        hit = hmac.compare_digest(_private_bytes(target), tag)
    except OSError:
        hit = False
    return target, tag, hit


def _write_private(target: Path, tag: bytes, *, create=False) -> None:
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(tag)
            if create:
                os.link(tmp, target)
            else:
                os.replace(tmp, target)
        finally:
            Path(tmp).unlink(missing_ok=True)
    except OSError:
        pass


class _EventCounts(dict):
    """Counts for one day, with a proof of the complete decoded JSONL input."""

    __slots__ = ("prefix", "admitted")
    prefix: tuple[int, bytes] | None


def _event_file_index(path: Path, *, previous=None, strict_io=False
                      ) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
    counts = _EventCounts()
    counts.admitted = []
    candidates: dict[str, dict[str, Any]] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="strict")
    except OSError:
        if strict_io:
            raise
        return {}, {}
    except UnicodeError:
        return {}, {}
    # A size or tail match is insufficient. Verify the entire old input, and only
    # extend across a complete record boundary. A torn last row must be reparsed.
    start = prior_count = 0
    prefix = getattr(previous[0], "prefix", None) if previous is not None else None
    if prefix is not None:
        n, digest = prefix
        if n <= len(text) and hashlib.sha256(text[:n].encode("utf-8")).digest() == digest:
            counts.update(previous[0])
            # A returned evidence row is mutable. Reuse validation decisions,
            # never its object or values. Read *all* fields from the authenticated
            # bytes, including nested metadata, in their original line order.
            prior_lines = text[:n].split('\n')[:-1]  # only LF-terminated prefixes qualify
            prior_count = len(prior_lines)
            counts.admitted.extend(previous[0].admitted)
            for position in counts.admitted:
                row = json.loads(prior_lines[position])
                candidates[row["id"]] = row
            start = n
    counts.prefix = ((len(text), hashlib.sha256(text.encode("utf-8")).digest())
                     if text.endswith("\n") else None)
    # Only complete days, only a cold parse. The digest covers precisely the
    # strict UTF-8 input after universal newline decoding. Older valid JSON
    # strings can contain literal U+2028, U+2029 or NEL; these are NOT rows.
    proof = (_day_tag(path, counts.prefix[1])
             if strict_io and previous is None and counts.prefix else None)
    lines = text[start:].split('\n')
    if lines[-1] == '':
        lines.pop()
    if proof and proof[2]:
        global _VERIFIED_DAY_HITS
        try:
            for position, line in enumerate(lines):
                row = json.loads(line)
                event_id = row["id"]
                counts[event_id] = counts.get(event_id, 0) + 1
                counts.admitted.append(position)
                candidates[event_id] = row
        except (ValueError, KeyError, TypeError, RecursionError):
            counts.clear()
            counts.admitted.clear()
            candidates.clear()
        else:
            _VERIFIED_DAY_HITS += 1
            return counts, candidates
    for position, line in enumerate(lines, prior_count):
        row = _json_object(line)
        identity = row or _loose_json_object(line)
        event_id = identity.get("id") if type(identity.get("id")) is str else ""
        if not _EVENT_ID_RE.fullmatch(event_id):
            continue
        counts[event_id] = counts.get(event_id, 0) + 1
        if _valid_event(row, path):
            counts.admitted.append(position)
            candidates[event_id] = row
    if proof and not proof[2] and len(counts.admitted) == len(lines):
        if os.name == "nt":
            try:
                import verified_days_windows
                verified_days_windows.store(proof[0], proof[1])
            except (OSError, ValueError):
                pass
        else:
            _write_private(proof[0], proof[1])
    return counts, candidates


def _event_index(memory_dir: Path, *, file_cache=None, signatures=None, per_file=None, retry=None,
                 changed=None,
                 ) -> tuple[dict[str, dict[str, Any]], set[str]]:
    candidates: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    root = memory_dir / "life" / "events"
    for path in sorted(root.glob("*.jsonl")) if root.exists() else []:
        key = path.as_posix()
        cached = file_cache.get(key) if file_cache is not None else None
        try:
            parsed = _cached_file_parse(
                path, lambda p: _event_file_index(p, previous=cached[1] if cached else None,
                                                  strict_io=True), file_cache, signatures)
        except OSError:
            parsed = None
        if parsed is None:
            if retry is not None:
                retry.add(key)
            continue
        file_counts, file_candidates = parsed
        if changed is not None and cached is not None and parsed is not cached[1]:
            changed.add(key)
        for event_id, count in file_counts.items():
            counts[event_id] = counts.get(event_id, 0) + count
        candidates.update(file_candidates)
        if per_file is not None:
            per_file.append((key, (signatures or {}).get(key), file_candidates))
    duplicates = {event_id for event_id, count in counts.items() if count != 1}
    for event_id in duplicates:
        candidates.pop(event_id, None)
    return candidates, duplicates


def event_row_indexable(row: dict[str, Any]) -> bool:
    """Увидит ли индекс доказательств эту строку жизни.

    Строка, которую индекс не принял, в журнале есть, а для провенанса её НЕТ:
    `_resolve_compact` отказывает сразу, значит свёртка с таким событием невалидна
    навсегда, её события не считаются покрытыми и сворачиваются снова и снова.
    Замер 21.09: во всей жизни таких строк шестнадцать, все по одной причине —
    текст с пробелом по краям (агенты шлют `\xa0` в конце), — и шести из них
    хватило, чтобы горячее кольцо комнаты Ouroboros не двигалось совсем.

    Спрашивается ДО вызова модели, поэтому берёт только правила строки: место файла
    проверяет сам индекс при сборке.
    """
    if not isinstance(row, dict):
        return False
    stamp = str(row.get("ts") or "")[:10]
    return _valid_event(row, Path(f"{stamp}.jsonl"))


def _valid_compact(meta: dict[str, Any], text: str, path: Path, memory_dir: Path) -> bool:
    if set(meta) != _COMPACT_KEYS:
        return False
    compact_id = meta.get("id")
    created_at = meta.get("created_at")
    chat_id = meta.get("chat_id")
    try:
        expected = path.resolve().relative_to(memory_dir.parent.resolve()).as_posix()
    except (OSError, ValueError):
        return False
    if (meta.get("schema") != "praxis.life.compact.v1"
            or type(compact_id) is not str
            or type(created_at) is not str
            or not _id_matches_timestamp(compact_id, created_at, _COMPACT_ID_RE)
            or path.stem != compact_id
            or text.splitlines()[1:2] != [f"# Compact {compact_id}"]
            or not _nonempty_string(chat_id, limit=256)
            or path.parent.name != _safe_chat_id(chat_id)
            or meta.get("path") != expected
            or _safe_relative_path(meta.get("path")) != expected.casefold()):
        return False
    if (type(meta.get("tier")) is not int or meta["tier"] < 1
            or type(meta.get("depth")) is not int or meta["depth"] < 1
            or type(meta.get("preservation_priority")) not in {int, float}
            or type(meta.get("preservation_priority")) is bool
            or not (1.0 <= float(meta["preservation_priority"]) <= MAX_COMPACT_PRESERVATION_PRIORITY)
            or type(meta.get("event_count")) is not int or meta["event_count"] < 0
            or any(type(meta.get(key)) is not bool for key in (
                "continued", "legacy", "degraded",
            ))
            or type(meta.get("source_event_ids")) is not list
            or type(meta.get("source_compact_ids")) is not list
            or type(meta.get("first_ts")) is not str
            or type(meta.get("last_ts")) is not str):
        return False
    event_ids = meta["source_event_ids"]
    compact_ids = meta["source_compact_ids"]
    if (any(type(value) is not str or not _EVENT_ID_RE.fullmatch(value) for value in event_ids)
            or any(type(value) is not str or not _COMPACT_ID_RE.fullmatch(value)
                   for value in compact_ids)
            or len(event_ids) != len(set(event_ids))
            or len(compact_ids) != len(set(compact_ids))
            or compact_id in compact_ids):
        return False
    has_sources = bool(event_ids or compact_ids)
    if has_sources:
        first, last = _utc_millis(meta["first_ts"]), _utc_millis(meta["last_ts"])
        created = _utc_millis(created_at)
        if (first is None or last is None or created is None or first > last or last > created
                or meta["event_count"] < 1):
            return False
    elif (meta["first_ts"] or meta["last_ts"] or meta["event_count"] != 0):
        return False
    return True


def _compact_file_index(path: Path, memory_dir: Path, *, text: str | None = None,
                        ) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
    counts: dict[str, int] = {}
    candidates: dict[str, dict[str, Any]] = {}
    if text is None:
        meta, text = _load_json_first_line(path, _ARTIFACT_META_RE, 2)
    else:
        if len(text) > 2_000_000:
            raise ValueError(f"oversized canonical compact: {path}")
        first = text.partition("\n")[0].strip()
        match = _ARTIFACT_META_RE.fullmatch(first)
        meta = _json_object(match.group(2)) if match else {}
    identity = meta
    if not identity:
        lines = text.splitlines()
        match = _ARTIFACT_META_RE.fullmatch(lines[0].strip()) if lines else None
        identity = _loose_json_object(match.group(2)) if match else {}
    compact_id = identity.get("id") if type(identity.get("id")) is str else ""
    if not _COMPACT_ID_RE.fullmatch(compact_id):
        return counts, candidates
    counts[compact_id] = 1
    if _valid_compact(meta, text, path, memory_dir):
        candidates[compact_id] = meta
    return counts, candidates


def _compact_index(memory_dir: Path, *, file_cache=None, signatures=None,
                   ) -> tuple[dict[str, dict[str, Any]], set[str]]:
    candidates: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    root = memory_dir / "life" / "compacts"
    for path in sorted(root.glob("*/*.md")) if root.exists() else []:
        parsed = _cached_file_parse(
            path, lambda target: _compact_file_index(target, memory_dir),
            file_cache, signatures)
        if parsed is None:
            continue
        file_counts, file_candidates = parsed
        for compact_id, count in file_counts.items():
            counts[compact_id] = counts.get(compact_id, 0) + count
        candidates.update(file_candidates)
    duplicates = {compact_id for compact_id, count in counts.items() if count != 1}
    return ({key: value for key, value in candidates.items() if key not in duplicates}, duplicates)


def claim_evidence_index(memory_dir: str | Path) -> dict[str, Any]:
    """Build one canonical evidence resolver for a batch of claim reads."""
    root = Path(memory_dir).resolve()
    paths = [
        *(root / "life" / "events").glob("*.jsonl"),
        *(root / "life" / "compacts").glob("*/*.md"),
        # Журнал свёрток входит в отпечаток: он участвует в решении о каноничности,
        # значит его изменение обязано сбрасывать кэш. Иначе привязка, записанная
        # секунду назад, не действовала бы до первого нового компакта.
        root / "life" / "places.json",
        *(root / "groups").glob("*.jsonl"),
    ]
    signatures: dict[str, tuple[str, int, int, int, str]] = {}
    # Only the frozen key needs sorting. Comparing thousands of Path instances
    # here used to duplicate the ordering work on every warm read.
    for path in paths:
        signature = _life_file_signature(path)
        if signature is not None:
            signatures[signature[0]] = signature
    key = root.as_posix()
    frozen = tuple(signatures[name] for name in sorted(signatures))
    with _EVIDENCE_LOCK:
        cached = _EVIDENCE_CACHE.get(key)
        if cached and cached[0] == frozen:
            return cached[1]
        file_cache = _EVIDENCE_FILE_CACHE.setdefault(key, {})
        per_file: list[tuple[str, Any, dict[str, dict[str, Any]]]] = []
        retry = set()
        changed = set()
        events, duplicate_events = _event_index(
            root, file_cache=file_cache, signatures=signatures, per_file=per_file, retry=retry,
            changed=changed)
        current_event_ids = _current_event_ids_incremental(
            key, per_file, duplicate_events, changed=changed)
        from edition_archive import verified_ids
        botapi_by_peer = {}
        current_event_ids = verified_ids(root, events, current_event_ids, by_peer=botapi_by_peer)
        compacts, duplicate_compacts = _compact_index(
            root, file_cache=file_cache, signatures=signatures)
        for stale in set(file_cache) - set(signatures):
            del file_cache[stale]
        result = {
            "memory_dir": root,
            "events": events,
            "current_event_ids": current_event_ids,
            "_botapi_by_peer": botapi_by_peer,
            "compacts": compacts,
            "duplicate_events": duplicate_events,
            "duplicate_compacts": duplicate_compacts,
            "places": places_index(root),
        }
        if cached:
            _carry_resolutions(cached[1], result)
        if not retry:  # Transient day read failures must not freeze a partial index.
            _EVIDENCE_CACHE[key] = (frozen, result)
        return result


def _publication_paths(root: Path) -> tuple[list[Path], list[Path], Path | None]:
    """Do not use glob for proof: directory enumeration errors are not absence."""
    def entries(directory):
        try:
            return list(directory.iterdir())
        except FileNotFoundError:
            return []

    life = root / "life"
    events = sorted(p for p in entries(life / "events") if p.suffix == ".jsonl")
    compacts = []
    for room in entries(life / "compacts"):
        try:
            room_paths = list(room.iterdir())
        except NotADirectoryError:
            continue
        compacts.extend(p for p in room_paths if p.suffix == ".md")
    places = life / "places.json"
    try:
        places.stat()
    except FileNotFoundError:
        places = None
    return events, sorted(compacts), places


def publication_evidence_stamp(memory_dir: str | Path) -> tuple:
    """Identity of the complete canonical file set under the publication proof."""
    events, compacts, places = _publication_paths(Path(memory_dir).resolve())
    paths = events + compacts + ([places] if places else [])
    stamp = []
    for path in paths:
        st = path.stat()
        stamp.append((path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return tuple(stamp)


#: Ключи только для полного чтения публикации: байты каждого журнала и SHA каждой свёртки.
_PUBLICATION_READ_EVENTS = "_publication_read_events"
_PUBLICATION_READ_COMPACTS = "_publication_read_compacts"


class PublicationEvidenceChanged(ValueError):
    """The canonical file set changed while assembling a publication proof."""


class EventJournalError(ValueError):
    """Public failure facts only: a filename need not actually be a calendar day."""

    def __init__(self, path: Path, line: int, reason: str):
        try:
            day = _dt.date.fromisoformat(path.stem).isoformat()
        except ValueError:
            day = ''
        self.issue = {'day': day if day == path.stem else '', 'line': line, 'reason': reason}
        super().__init__(self.issue)


def _publication_event_rows(path: Path, data: bytes, *, offset: int = 0) -> Iterable[dict[str, Any]]:
    """The same strict proof for whole days and concurrent appends. Count physical LF rows."""
    first = data.count(b'\n', 0, offset) + 1
    stream = io.BytesIO(data)
    stream.seek(offset)
    for number, raw in enumerate(stream, first):
        if b'\x00' in raw:
            raise EventJournalError(path, number, 'nul_gap')
        try:
            line = raw.decode('utf-8')
            if not raw.endswith(b'\n'):
                raise EventJournalError(path, number, 'missing_final_lf')
            if not line.strip():
                continue
            row = _json_object(line)
        except UnicodeDecodeError:
            raise EventJournalError(path, number, 'invalid_utf8') from None
        except RecursionError:
            raise EventJournalError(path, number, 'invalid_json') from None
        if not row:
            raise EventJournalError(path, number, 'invalid_json')
        yield row


def publication_evidence_index(memory_dir: str | Path, *, place=None, belongs=None) -> tuple[dict[str, Any], tuple]:
    """Fresh complete read for publication only; never seed the tolerant read cache."""
    root = Path(memory_dir).resolve()
    stamp = publication_evidence_stamp(root)
    events, compacts, places = {}, {}, {}
    event_counts, compact_counts = {}, {}
    revision_rows = []
    # 06.12: длина и отпечаток прочитанного текста каждого журнала событий — чтобы сверка
    # перед публикацией отличала дописанную строку от переписанного файла (`publication_drift`).
    read_events: dict[str, tuple[int, str]] = {}
    read_compacts: dict[str, str] = {}
    for path, _, _, size, *_ in stamp:
        raw = path.read_bytes()
        # Charge even a concurrent append *before* read_bytes to the tail check.
        # Non-event files and the unscoped index still require a stable stamp.
        if place is not None and path.suffix == '.jsonl':
            if len(raw) < size:
                raise PublicationEvidenceChanged('journal shortened during proof')
            raw = raw[:size]
        if path.suffix == ".jsonl":
            read_events[path.as_posix()] = (len(raw), hashlib.sha256(raw).hexdigest())
            for row in _publication_event_rows(path, raw):
                # Even a readable but unindexable revision may supersede a
                # proven event. Its own ID must not become a proven source.
                if telegram_message_key(row) is not None:
                    revision_rows.append(row)
                eid = row.get("id")
                if type(eid) is not str or not _EVENT_ID_RE.fullmatch(eid):
                    continue
                event_counts[eid] = event_counts.get(eid, 0) + 1
                if _valid_event(row, path):
                    events[eid] = row
            continue
        text = raw.decode("utf-8", errors="strict")
        if path.suffix == ".md":
            read_compacts[path.as_posix()] = hashlib.sha256(raw).hexdigest()
            counts, candidates = _compact_file_index(path, root, text=text)
            if not counts:
                raise ValueError(f"unidentifiable canonical compact: {path}")
            for cid in counts:
                compact_counts[cid] = compact_counts.get(cid, 0) + 1
            compacts.update(candidates)
        else:
            places = _json_object(text)
            if (not places and text.strip() != "{}") or any(
                not isinstance(value, str) for value in places.values()
            ):
                raise ValueError(f"invalid canonical place bindings: {path}")
    now = publication_evidence_stamp(root)
    if now != stamp:
        def fixed(files):
            return [entry for entry in files if entry[0].suffix != '.jsonl']
        if place is None or fixed(now) != fixed(stamp):
            raise PublicationEvidenceChanged("canonical evidence changed during publication proof")
    duplicate_events = {eid for eid, count in event_counts.items() if count != 1}
    duplicate_compacts = {cid for cid, count in compact_counts.items() if count != 1}
    events = {eid: row for eid, row in events.items() if eid not in duplicate_events}
    # Match revisions by row identity, not by an id supplied by an invalid row.
    current_revisions = {id(row) for row in current_conversation_events(revision_rows)}
    current = frozenset(eid for eid, row in events.items()
                        if telegram_message_key(row) is None or id(row) in current_revisions)
    proof = {"memory_dir": root, "events": events, "current_event_ids": current,
            "compacts": {cid: row for cid, row in compacts.items() if cid not in duplicate_compacts},
            "duplicate_events": duplicate_events, "duplicate_compacts": duplicate_compacts,
            "places": places, _PUBLICATION_READ_EVENTS: read_events,
            _PUBLICATION_READ_COMPACTS: read_compacts}
    if now != stamp:
        publication_drift(root, proof, stamp, place=place, belongs=belongs)
    return proof, stamp  # the final check must examine the entire tail again


def publication_place_scope(places: dict[str, str] | None, place: str) -> frozenset[str]:
    """Ключи, которые карта мест относит к месту: их события и свёртки — собственные источники места."""
    key = str(place)
    bound = places or {}
    return frozenset(candidate for candidate in (*bound, key)
                     if same_conversation(candidate, key, bound))


def _publication_appended_rows(path: Path, read: tuple[int, str] | None) -> list[dict[str, Any]]:
    """Строки, дописанные в журнал событий после полного чтения.

    Прежний текст сверяется по длине и отпечатку: совпал — новый файл отличается только
    хвостом, и разбирать нужно его. Переписанный файл почленно не разобрать — он останавливает
    публикацию, как прежде останавливало любое изменение. Оборванная последняя строка или
    недекодируемый хвост могут ещё дописывать: `publication_drift` повторит проверку.
    """
    data = path.read_bytes()
    length = 0
    if read is not None:
        length, digest = read
        if len(data) < length or hashlib.sha256(data[:length]).hexdigest() != digest:
            raise ValueError(f"canonical events file rewritten before publication: {path.name}")
        if length and not data.endswith(b'\n', 0, length):
            raise EventJournalError(path, data.count(b'\n', 0, length) + 1, 'missing_final_lf')
    return list(_publication_event_rows(path, data, offset=length))


def _publication_drift_once(root: Path, evidence: dict[str, Any], stamp: tuple, place: str,
                            belongs) -> dict[str, int]:
    now = publication_evidence_stamp(root)
    if now == stamp:
        return {"changed": 0, "foreign": 0}
    old = {entry[0]: entry for entry in stamp}
    fresh = {entry[0]: entry for entry in now}
    events = evidence.get("events") or {}
    places = evidence.get("places") or {}
    read_events = evidence.get(_PUBLICATION_READ_EVENTS)
    read_compacts = evidence.get(_PUBLICATION_READ_COMPACTS)
    if read_events is None or read_compacts is None:
        # Полное чтение без записей о файлах — более старый индекс: доказать «чужое» нечем.
        raise ValueError("canonical sources changed before publication")
    known_compacts = (frozenset(evidence.get("compacts") or ())
                      | frozenset(evidence.get("duplicate_compacts") or ()))
    if belongs is None:
        bound = dict(places)
        belongs = lambda key: same_conversation(key, place, bound)       # noqa: E731
    lineage: frozenset[tuple[str, int]] | None = None

    def is_own(row: dict[str, Any]) -> bool:
        """Касается ли дописанная строка доказательства этого места."""
        nonlocal lineage
        event_id = row.get("id")
        if type(event_id) is str and event_id in events:
            return True                        # вторая строка с тем же id делает событие недоказуемым
        if belongs(row.get("chat_id")):
            return True
        key = telegram_message_key(row)
        if key is None:
            return False
        if lineage is None:
            # Ревизия меняет актуальность событий места и из-под чужого ключа того же пира.
            lineage = frozenset(
                found for known in events.values() if belongs(known.get("chat_id"))
                for found in (telegram_message_key(known),) if found is not None)
        return key in lineage

    changed = [path for path in old if fresh.get(path) != old[path]]
    changed += [path for path in fresh if path not in old]
    foreign = 0
    for path in changed:
        if path not in fresh:
            raise ValueError(f"canonical evidence file removed before publication: {path.name}")
        if path.suffix == ".jsonl":
            if path in old and fresh[path][1:3] != old[path][1:3]:
                raise ValueError(f"canonical events file replaced before publication: {path.name}")
            read = read_events.get(path.as_posix()) if path in old else None
            for row in _publication_appended_rows(path, read):
                if is_own(row):
                    raise PublicationEvidenceChanged("canonical sources changed before publication")
                foreign += 1
        elif path.suffix == ".md":
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="strict")
            counts, candidates = _compact_file_index(path, root, text=text)
            if not counts:
                raise ValueError(f"unidentifiable canonical compact: {path}")
            if path in old:
                # Свёртки неизменяемы целиком, не только в метаданных: поздняя правка любой
                # части прежнего текста останавливает публикацию. Смена лишь файловых метаданных
                # при неизменных байтах не делает её другой свёрткой.
                digest = hashlib.sha256(raw).hexdigest()
                if read_compacts.get(path.as_posix()) != digest:
                    raise ValueError(f"canonical compact text changed before publication: {path.name}")
                if ((candidates.get(path.stem) or {})
                        != (evidence.get("compacts") or {}).get(path.stem)):
                    raise ValueError(f"canonical compact rewritten before publication: {path.name}")
                foreign += 1
                continue
            for cid in counts:
                if cid in known_compacts:
                    raise ValueError("canonical sources changed before publication")
                if belongs((candidates.get(cid) or {}).get("chat_id")):
                    raise PublicationEvidenceChanged("canonical sources changed before publication")
                foreign += 1
        else:
            text = path.read_text(encoding="utf-8", errors="strict")
            data = _json_object(text)
            if (not data and text.strip() != "{}") or any(
                    not isinstance(value, str) for value in data.values()
            ):
                raise ValueError(f"invalid canonical place bindings: {path}")
            if publication_place_scope(data, place) != publication_place_scope(places, place):
                raise ValueError("canonical place bindings changed before publication")
            foreign += 1
    return {"changed": len(changed), "foreign": foreign}


def publication_drift(memory_dir: str | Path, evidence: dict[str, Any], stamp: tuple, *,
                      place: str, belongs=None, attempts: int = 3) -> dict[str, int]:
    """Что изменилось после полного чтения `publication_evidence_index`, и касается ли это места.

    Прежняя сверка перед публикацией сравнивала отпечаток ВСЕЙ жизни: любое дописание в любом
    месте срывало уже доказанную свёртку этого. Доказательство свёртки опирается на источники
    своего места — его события, его свёртки, его связи; чужая запись в нём не участвует.

    Возвращает `{"changed": n, "foreign": n}`. Поднимает `ValueError`, если изменилось что-то
    своё: событие места (в том числе ревизия его сообщения из-под другого ключа того же пира),
    свёртка места или совпавший с чужим id, связь места, — а также то, что здесь не разобрать:
    удалённый, заменённый или переписанный файл, недекодируемая строка.

    `belongs(key)` — принадлежит ли ключ разговору места (журнал свёрток и реестр маршрутов,
    тем же правилом, что сборка событий места); без него — только журнал свёрток.
    """
    tries = max(1, int(attempts))
    for attempt in range(tries):
        try:
            return _publication_drift_once(Path(memory_dir).resolve(), evidence, stamp,
                                           str(place), belongs)
        except (OSError, EventJournalError) as failure:
            if attempt + 1 >= tries:
                if isinstance(failure, EventJournalError):
                    raise
                raise ValueError("canonical evidence changed during publication proof "
                                 f"({failure})") from failure
            _time.sleep(0.02 * (attempt + 1))
    raise AssertionError("unreachable")


def _meta_strings(meta: dict[str, Any], *keys: str) -> bool:
    return all(_nonempty_string(meta.get(key), limit=2000) for key in keys)


def _direct_receipt_eligible(row: dict[str, Any]) -> bool:
    source = str(row.get("source") or "").casefold()
    kind = str(row.get("kind") or "").casefold()
    if (source, kind) not in _DIRECT_SOURCE_KINDS:
        return False
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    source_id = row.get("source_id")
    if not _nonempty_string(source_id, limit=1000):
        return False
    if kind == "owner_clarification":
        return (
            row.get("direction") == "in"
            and row.get("chat_id") is not None
            and meta.get("authenticated_owner") is True
            and _meta_strings(meta, "principal_id")
        )
    if kind == "run_episode":
        return (
            row.get("direction") == "internal"
            and meta.get("run_id") == source_id
            and _meta_strings(meta, "run_id", "status", "recap", "context_snapshot")
            and bool(_safe_relative_path(meta.get("recap")))
            and bool(_safe_relative_path(meta.get("context_snapshot")))
        )
    if kind == "computer_episode":
        artifacts = meta.get("artifacts")
        return (
            row.get("direction") == "internal"
            and bool(row.get("refs"))
            and _meta_strings(meta, "device_id", "outcome", "evidence_map")
            and bool(_safe_relative_path(meta.get("evidence_map")))
            and type(artifacts) is list
        )
    if kind == "artifact_receipt":
        sha256 = meta.get("sha256")
        return (
            row.get("direction") == "internal"
            and _meta_strings(meta, "path")
            and bool(_safe_relative_path(meta.get("path")))
            and type(sha256) is str
            and bool(re.fullmatch(r"[0-9a-f]{64}", sha256))
            and type(meta.get("size")) is int
            and meta["size"] >= 0
        )
    if kind == "computer_observation":
        return (
            row.get("direction") == "internal"
            and _meta_strings(meta, "device_id", "task_id", "status")
            and bool(row.get("refs"))
        )
    return False


def _event_evidence_class(row: dict[str, Any]) -> tuple[bool, bool]:
    """Return (automatic cue, authenticated direct observation)."""
    source = str(row.get("source") or "").casefold()
    kind = str(row.get("kind") or "").casefold()
    if source in _AUTO_DENIED_SOURCES:
        return False, False
    if source == "telegram" and kind == "conversation_message":
        # Telegram messages remain useful historical cues, but actor prose is not
        # direct proof of the proposition a formation model inferred from it.
        enough = (
            row.get("chat_id") is not None
            and row.get("direction") in {"in", "out"}
            and _nonempty_string(row.get("source_id"), limit=1000)
        )
        return bool(enough), False
    direct = _direct_receipt_eligible(row)
    if kind == "run_episode":
        # A run episode is a trustworthy receipt, but its text embeds the wake prompt,
        # runtime context and recap.  Re-injecting that envelope automatically makes
        # each social pulse inherit earlier pulses recursively.  Keep it available to
        # explicit recall and as direct provenance without making it a silent cue.
        return False, direct
    return direct, direct


def self_event_automatic_recall_allowed(row: dict[str, Any]) -> bool:
    """Keep run-generated reflections explicit without hiding lived observations.

    ``lived_turn`` joins that list for a quantitative reason, not a doctrinal one: her
    turn archive grows by a few hundred rows a day, so admitting it to ambient recall
    would drown every genuine cue in her own recent chatter.  It stays fully findable —
    the point of archiving it at all — but only when she goes looking.
    """
    return str(row.get("kind") or "").casefold() not in ("run_reflection", "lived_turn")


def event_automatic_recall_allowed(row: dict[str, Any]) -> bool:
    """Return whether an already validated life event is an automatic cue.

    Validation and global duplicate rejection happen in ``claim_evidence_index``.
    Keeping this second decision separate means a real Telegram message or typed
    machine receipt remains usable context, while formation/model prose never gains
    authority merely because it was appended to the event stream.
    """
    return _event_evidence_class(row)[0]


def _invalid_resolution() -> dict[str, Any]:
    return {
        "valid": False, "automatic": False, "leaves": [], "direct": False,
        "first_ts": "", "last_ts": "", "superseded": [],
    }


def current_ids_view(evidence: Any) -> frozenset[str] | set[str]:
    """`current_event_ids` индекса — для проверки членства, без копии.

    26.09 (py-spy на проде после рестарта): здесь по месту стояло
    `set(evidence.get("current_event_ids") or ())` — копия ~60 тыс. id (4,2 мс) на КАЖДОЕ
    разрешение свёртки, включая каждого предка в рекурсии. Родословные её AbstractDL —
    44 731 узел за проход, то есть 186 с одной только копии на режим; `refresh_debt` этого
    места — 529 с, и плательщик долга зовёт его на каждое из 242 мест после старта. Индекс
    отдаёт frozenset; членство в нём — то же самое, что в копии. Звать только для `in`.
    """
    value = evidence.get("current_event_ids") or frozenset()
    return value if isinstance(value, (set, frozenset)) else frozenset(value)


def _resolve_compact(compact_id: str, evidence: dict[str, Any], stack: set[str],
                     *, require_current: bool = True) -> dict[str, Any]:
    """Разрешение свёртки. Два режима, и различие между ними — её слово 21.08.

    `require_current=True` — ПОКАЗ И ЦИТАТА. Строгий путь: каждое исходное событие
    обязано быть текущей ревизией своего сообщения. Сослаться на текст, который потом
    переписали, нельзя, и показать его в живом кадре тоже.

    `require_current=False` — ПОКРЫТИЕ. Отвечает на другой вопрос: было ли это событие
    уже свёрнуто. Позднейшая правка сообщения не отменяет того, что событие свёрнуто:
    отредактированное сообщение не переставало быть сказанным. Раньше обоими вопросами
    заведовала одна проверка, и одна правка одного сообщения делала недействительной
    ВСЮ свёртку — вместе с сотней чужих событий. Замер 21.08 по AbstractDL: 245 из 310
    компактов мертвы, их события возвращались в горячее кольцо на каждой правке, кольцо
    выросло до 3802 при потолке 125.

    Всё остальное — существование события, принадлежность месту, целость графа,
    event_count, границы времени, циклы — проверяется В ОБОИХ режимах одинаково.
    Ослабляется ровно одна проверка и ровно для одного вопроса.

    `superseded` — исходные события, переставшие быть текущими. Это причина, по которой
    свёртка годна для покрытия и не годна для показа, и список затронутых событий.
    """
    # Keep the depth-first validation order, but keep its frames on the heap.
    # A single output list avoids copying the prefix at every rolling edge.
    # Duplicate leaves invalidate the root, even across disjoint child paths;
    # Telegram revision lineages are still checked only within each node.
    leaves: list[str] = []
    seen_events: set[str] = set()
    superseded: list[str] = []
    active = set(stack)
    # Only private, freshly proved child results in this exact batch and mode.
    subtrees = evidence.subtrees if isinstance(evidence, _RecordingEvidence) else None
    frames = []
    node_id = compact_id
    current_ids = current_ids_view(evidence)
    child_result = None
    while True:
        if node_id is not None:
            if node_id in active:
                return _invalid_resolution()
            saved = subtrees.get(node_id) if subtrees and frames else None
            if saved is not None:
                result, (events, nodes) = saved
                # Preserve DFS order, all transitive invalidation grounds and
                # both duplicate checks. On overlap let the ordinary walk decide.
                if active.isdisjoint(nodes) and seen_events.isdisjoint(result["leaves"]):
                    evidence.events_seen.update(events)
                    evidence.compacts_seen.update(nodes)
                    leaves.extend(result["leaves"])
                    seen_events.update(result["leaves"])
                    superseded.extend(result["superseded"])
                    subtrees.move_to_end(node_id)
                    child_result = result
                    node_id = None
                    continue
            active.add(node_id)
            frames.append((node_id, _resolve_compact_node(
                node_id, evidence, current_ids, require_current,
                leaves, seen_events, superseded)))
        try:
            node_id = frames[-1][1].send(child_result)
            child_result = None
        except StopIteration as done:
            active.remove(frames.pop()[0])
            child_result = done.value
            if not child_result["valid"]:
                return child_result
            if not frames:
                return dict(child_result, leaves=leaves, superseded=superseded)
            node_id = None


def _resolve_compact_node(compact_id: str, evidence: dict[str, Any],
                          current_ids: set[str] | frozenset[str], require_current: bool,
                          leaves: list[str], seen_events: set[str], superseded: list[str]
                          ) -> Generator[str, dict[str, Any], dict[str, Any]]:
    """Validate one node, yielding child IDs and receiving their bound summaries."""
    meta = (evidence.get("compacts") or {}).get(compact_id)
    if not isinstance(meta, dict):
        return _invalid_resolution()
    first_leaf = len(leaves)
    timestamps: list[str] = []
    lineages: set[tuple[str, int]] = set()
    automatic = not bool(meta.get("legacy") or meta.get("degraded"))
    direct = True
    event_ids = meta.get("source_event_ids") or ()
    child_ids = meta.get("source_compact_ids") or ()
    tier, depth = meta.get("tier"), meta.get("depth")
    if event_ids and child_ids and len(child_ids) != 1:
        return _invalid_resolution()
    if event_ids and not child_ids and not meta.get("legacy") and (tier, depth) != (1, 1):
        return _invalid_resolution()
    for event_id in event_ids:
        event_id = str(event_id)
        row = (evidence.get("events") or {}).get(event_id)
        # КАЖДОЕ событие доказывается ЯВНО и в обоих режимах. Раньше эти четыре
        # проверки никто не писал: их неявно сторожило членство в current_event_ids —
        # туда попадают только conversation_message с телеграмной идентичностью.
        # Сняв членство ради покрытия, я снял и сторожа: публичный `compact_coverage`
        # начал принимать `run_episode`, чужую схему и строку, чей `id` не равен
        # ключу (воспроизведено пробником 21.08, её P0). Ослаблять разрешено ровно
        # одно — членство; всё остальное обязано быть доказано здесь.
        if (not isinstance(row, dict)
                or row.get("schema") != "praxis.life.event.v1"
                or str(row.get("id") or "") != event_id
                or row.get("chat_id") is None
                or not same_conversation(row.get("chat_id"), meta.get("chat_id"),
                                         evidence.get("places"))):
            return _invalid_resolution()
        if event_id not in current_ids:
            if require_current:
                return _invalid_resolution()
            # ОСЛАБЛЕНИЕ ЗДЕСЬ УЗКОЕ И ОБУСЛОВЛЕННОЕ. Не быть текущим событие может
            # ровно по одной законной причине: это телеграмное сообщение, вытесненное
            # своей же поздней ревизией (`current_conversation_event_ids`: «every
            # non-Telegram event remains eligible; only Telegram message lineages
            # collapse»). Любая другая причина — чужой вид, подделка, событие вне
            # ленты — остаётся отказом в ОБОИХ режимах.
            lineage = telegram_message_key(row)
            if str(row.get("kind") or "") != "conversation_message" or lineage is None:
                return _invalid_resolution()
            # Ещё одно, что молча гарантировало членство: внутри ОДНОЙ свёртки не
            # могло оказаться двух ревизий одного сообщения — текущая ревизия ровно
            # одна. В режиме покрытия такая свёртка прошла бы, и текущая ревизия
            # оказалась бы «уже свёрнутой», то есть невидимой и негорячей. Сверяем
            # только внутри своей свёртки: ветвь родителей ЗАКОННО может нести
            # старую ревизию в одном компакте и новую в другом — это история, а не
            # подделка.
            superseded.append(event_id)
        else:
            lineage = telegram_message_key(row)
        if lineage is not None:
            if lineage in lineages:
                return _invalid_resolution()
            lineages.add(lineage)
        if event_id in seen_events:
            return _invalid_resolution()
        seen_events.add(event_id)
        leaves.append(event_id)
        timestamps.append(str(row.get("ts") or ""))
        event_automatic, event_direct = _event_evidence_class(row)
        automatic = automatic and event_automatic
        direct = direct and event_direct
    for child_id in child_ids:
        child = (evidence.get("compacts") or {}).get(str(child_id))
        if not isinstance(child, dict) or child.get("legacy"):
            return _invalid_resolution()
        child_tier, child_depth = child.get("tier"), child.get("depth")
        if not all(type(value) is int for value in (tier, depth, child_tier, child_depth)):
            return _invalid_resolution()
        # Rolling uses exactly one predecessor at the same tier and adds one
        # level. An ordinary tier fold consumes only lower, shallower children.
        if event_ids:
            if tier != child_tier or depth != child_depth + 1:
                return _invalid_resolution()
        elif tier <= child_tier or depth <= child_depth:
            return _invalid_resolution()
        if not same_conversation(child.get("chat_id"), meta.get("chat_id"), evidence.get("places")):
            return _invalid_resolution()
        # The explicit driver resumes this node only after a valid child.
        resolved = yield str(child_id)
        timestamps.extend([resolved["first_ts"], resolved["last_ts"]])
        automatic = automatic and bool(resolved["automatic"])
        direct = direct and bool(resolved["direct"])
    timestamps = [value for value in timestamps if value]
    first_ts = min(timestamps, default="")
    last_ts = max(timestamps, default="")
    count = len(leaves) - first_leaf
    if (not count
            or meta.get("event_count") != count
            or meta.get("first_ts") != first_ts
            or meta.get("last_ts") != last_ts):
        return _invalid_resolution()
    return {"valid": True, "automatic": automatic, "direct": direct,
            "first_ts": first_ts, "last_ts": last_ts}


def _resolve_claim_evidence(meta: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    leaves: list[str] = []
    automatic, direct = True, True
    current_ids = current_ids_view(evidence)
    for ref in meta.get("evidence_ids") or []:
        ref = str(ref)
        if _EVENT_ID_RE.fullmatch(ref):
            row = (evidence.get("events") or {}).get(ref)
            if (not isinstance(row, dict)
                    or ref not in current_ids):
                return _invalid_resolution()
            leaves.append(ref)
            event_automatic, event_direct = _event_evidence_class(row)
            automatic = automatic and event_automatic
            direct = direct and event_direct
        elif _COMPACT_ID_RE.fullmatch(ref):
            # Через memo: тот же строгий режим и тот же ответ (функция чистая),
            # но родословная свёртки не переигрывается на каждый claim заново.
            resolved = _memoized_resolution(ref, evidence, require_current=True)
            if not resolved["valid"]:
                return resolved
            leaves.extend(resolved["leaves"])
            automatic = automatic and bool(resolved["automatic"])
            direct = direct and bool(resolved["direct"])
        else:
            return _invalid_resolution()
    unique_leaves = list(dict.fromkeys(leaves))
    if len(unique_leaves) != len(leaves):
        return _invalid_resolution()
    return {
        "valid": bool(leaves), "automatic": bool(leaves) and automatic,
        "leaves": unique_leaves, "direct": bool(leaves) and direct,
    }


_RESOLUTION_MEMO_KEY = "_compact_resolutions"
_RESOLUTION_DEPS_KEY = "_compact_resolution_deps"


class _RecordingMap:
    """`.get`-обёртка словаря, записывающая КАЖДЫЙ спрошенный ключ.

    И найденный, и отсутствующий: отсутствие — тоже основание. Разрешение, упавшее
    на пропавшем событии, обязано пересчитаться, когда событие появится."""
    __slots__ = ("_base", "_seen")

    def __init__(self, base: dict[str, Any], seen: set[str]) -> None:
        self._base = base
        self._seen = seen

    def get(self, key: Any, default: Any = None) -> Any:
        self._seen.add(str(key))
        return self._base.get(key, default)

    def __bool__(self) -> bool:
        # `(evidence.get("events") or {})` не должен подменить регистратор пустышкой.
        return True


class _RecordingEvidence:
    """Индекс глазами `_resolve_compact`: та же семантика, плюс запись оснований.

    `_resolve_compact` читает из индекса ровно четыре ключа (проверено построчно в
    докстринге `_memoized_resolution`): `events` и `compacts` заворачиваются в
    регистраторы, `current_event_ids` и `places` отдаются как есть — членство в них
    влияет только на события и свёртки, которые разрешение и так спросило."""
    __slots__ = ("_base", "_events", "_compacts", "events_seen", "compacts_seen", "subtrees")

    def __init__(self, base: dict[str, Any]) -> None:
        self._base = base
        self.subtrees = None
        self.events_seen: set[str] = set()
        self.compacts_seen: set[str] = set()
        self._events = _RecordingMap(base.get("events") or {}, self.events_seen)
        self._compacts = _RecordingMap(base.get("compacts") or {}, self.compacts_seen)

    def get(self, key: Any, default: Any = None) -> Any:
        if key == "events":
            return self._events
        if key == "compacts":
            return self._compacts
        return self._base.get(key, default)


def _carry_resolutions(previous: dict[str, Any], result: dict[str, Any]) -> None:
    """Перенести в новый индекс разрешения, чьё основание не менялось.

    Прежде memo умирал ЦЕЛИКОМ на каждой пересборке — а она дописывает жизнь раз в
    минуту, то есть все ~1000 разрешений пересчитывались на каждый ход. Дозапись в
    конец журнала не меняет прошлого: переносится всякое разрешение, из чьих
    оснований (записанных `_RecordingEvidence`) не изменилось НИ ОДНО.

    «Изменилось» для события: появилось, исчезло, поменяло строку, сменило членство
    в current_event_ids (поздняя ревизия вытесняет раннюю!) или в дубликатах. Для
    свёртки — то же самое по её мете. Смена places роняет перенос целиком: карта мест
    участвует в same_conversation, а какие разрешения на неё опирались, дёшево не
    узнать. Чистота `_resolve_compact` от всего, кроме этих входов, — её же
    задокументированное свойство, на нём и стоит перенос."""
    memo = dict(previous.get(_RESOLUTION_MEMO_KEY) or {})
    deps = dict(previous.get(_RESOLUTION_DEPS_KEY) or {})
    if not memo:
        return
    if (previous.get("places") or {}) != (result.get("places") or {}):
        return
    old_events = previous.get("events") or {}
    new_events = result.get("events") or {}
    changed_events = old_events.keys() ^ new_events.keys()
    for event_id, old_row in old_events.items():
        new_row = new_events.get(event_id)
        # Строки из неизменённых файлов — те же объекты (пофайловый кэш), поэтому
        # почти всё решается сравнением идентичности, без сравнения словарей.
        if old_row is not new_row and old_row != new_row:
            changed_events.add(event_id)
    changed_events |= ((previous.get("current_event_ids") or frozenset())
                       ^ (result.get("current_event_ids") or frozenset()))
    changed_events |= ((previous.get("duplicate_events") or set())
                       ^ (result.get("duplicate_events") or set()))
    old_compacts = previous.get("compacts") or {}
    new_compacts = result.get("compacts") or {}
    changed_compacts: set[str] = set(old_compacts.keys() ^ new_compacts.keys())
    for compact_id in old_compacts.keys() & new_compacts.keys():
        old_meta, new_meta = old_compacts[compact_id], new_compacts[compact_id]
        if old_meta is not new_meta and old_meta != new_meta:
            changed_compacts.add(compact_id)
    changed_compacts |= ((previous.get("duplicate_compacts") or set())
                         ^ (result.get("duplicate_compacts") or set()))
    # Symmetric difference of two near-identical large dict views may leave
    # a one-element set with hundreds of thousands of empty slots. Iterate
    # that sparse table only once, not once per dependent compact below.
    changed_events = set(changed_events)
    changed_compacts = set(changed_compacts)
    carried_memo: dict[Any, dict[str, Any]] = {}
    carried_deps: dict[Any, tuple[frozenset[str], frozenset[str]]] = {}
    # A validity batch shares one dependency pair across many entries. Keep
    # the pairs alive in deps and check each pair just once per rebuild.
    checked = {}
    for memo_key, resolved in memo.items():
        dep = deps.get(memo_key)
        if dep is None:
            continue
        unchanged = checked.get(id(dep))
        if unchanged is None:
            dep_events, dep_compacts = dep
            unchanged = checked[id(dep)] = (dep_events.isdisjoint(changed_events)
                                           and dep_compacts.isdisjoint(changed_compacts))
        if unchanged:
            carried_memo[memo_key] = resolved
            carried_deps[memo_key] = dep
    if carried_memo:
        result[_RESOLUTION_MEMO_KEY] = carried_memo
        result[_RESOLUTION_DEPS_KEY] = carried_deps


def _memoized_resolution(compact_id: str, evidence_index: dict[str, Any], *,
                         require_current: bool, _subtrees=None) -> dict[str, Any]:
    """Разрешение свёртки — ЧИСТАЯ функция от индекса доказательств.

    Проверено построчно: `_resolve_compact` не открывает ни одного файла и читает
    только `events`, `compacts`, `current_event_ids` и `places` того словаря, который
    ему передали. Значит один и тот же ответ на один и тот же индекс — не оптимизм,
    а свойство функции, и хранить его можно ровно столько, сколько живёт индекс.

    Память лежит В САМОМ индексе намеренно. Он уже кэшируется в `_EVIDENCE_CACHE` по
    отпечатку файлов жизни, и любое их изменение отдаёт НОВЫЙ словарь — вместе с
    которым уходит и память. Отдельный кэш пришлось бы сбрасывать вручную, и он бы
    однажды пережил своё основание.

    Зачем: на живом дереве 1056 компактов разрешались 2232 раза за один обход, каждый
    раз с нуля вместе со всей родословной. Замер 28.08: 12.4 с -> 8.5 с, состав
    источников тот же (12 684).
    """
    memo = evidence_index.get(_RESOLUTION_MEMO_KEY)
    if memo is None:
        memo = evidence_index[_RESOLUTION_MEMO_KEY] = {}
    key = (str(compact_id), bool(require_current))
    hit = memo.get(key)
    if hit is None:
        deps = evidence_index.get(_RESOLUTION_DEPS_KEY)
        if deps is None:
            deps = evidence_index[_RESOLUTION_DEPS_KEY] = {}
        # Основания пишутся ЗДЕСЬ, на промахе: разрешение считается один раз на
        # индекс, и вместе с ответом запоминается, какие события и свёртки оно
        # спрашивало. `_carry_resolutions` переносит ответ в следующий индекс, пока
        # ни одно из оснований не изменилось. Гонка двух потоков на одном ключе
        # безвредна: функция чистая, оба посчитают одно и то же.
        view = _RecordingEvidence(evidence_index)
        view.subtrees = _subtrees
        hit = _resolve_compact(str(compact_id), view, set(),
                               require_current=require_current)
        grounds = (frozenset(view.events_seen), frozenset(view.compacts_seen))
        if _subtrees is not None and hit["valid"] and len(hit["leaves"]) <= 8192:
            # Snapshot before publishing the mutable public result. Bound both
            # entry count and retained leaf references. Discard at batch end.
            saved = dict(hit, leaves=tuple(hit["leaves"]), superseded=tuple(hit["superseded"]))
            if len(_subtrees) >= 256:
                _subtrees.popitem(last=False)
            _subtrees[str(compact_id)] = (saved, grounds)
        memo[key] = hit
        deps[key] = grounds
    return hit


def compact_evidence(compact_id: str, evidence_index: dict[str, Any]) -> dict[str, Any]:
    """Public, read-only resolution used by formation before it cites a compact.

    СТРОГИЙ путь: показ, цитирование, обычный поиск. Не ослаблен ни на знак."""
    return _memoized_resolution(compact_id, evidence_index, require_current=True)


def compact_coverage(compact_id: str, evidence_index: dict[str, Any]) -> dict[str, Any]:
    """Покрытие: было ли это событие уже свёрнуто. Её решение 21.08.

    Отвечает ТОЛЬКО на вопрос пересборки состояния — что не должно вернуться в
    горячее кольцо. Для показа и цитаты этого мало: `superseded` называет исходные
    события, чья ревизия устарела, и такая свёртка обязана считаться `needs_refresh`,
    а её recap — не ехать в живой кадр."""
    return _memoized_resolution(compact_id, evidence_index, require_current=False)


# ---------------------------------------------------------------------------
# Валидность БЕЗ упорядоченного списка листьев — 05.12.2026.
#
# Блокер кандидата 7991a7f5 (задача d32e7c5c). `_filter_compact_graph` спрашивает о
# каждой свёртке места два вопроса — «можно показать» и «уже свёрнуто» — и на каждый
# получал ПОЛНЫЙ ответ: упорядоченные `leaves`, `superseded` и основания, то есть весь
# вывод своего поддерева. Для rolling-цепочки с одним событием на поколение это сумма
# длин: i посещений у поколения i, Θ(n²). На 2856 поколениях — по 4,08 млн посещений узла
# на режим, столько же ссылок в `leaves` и в основаниях, на каждый холодный индекс, под
# замком места. Диагностика координатора: 25-секундный пробник не вернулся из
# `_resolve_compact_node`, полный пробник — из подготовки refresh за 360 с.
#
# Здесь тот же вопрос решается тем же кодом проверки, но лист попадает в доказательство
# один раз на путь, а не один раз на каждого предка:
#
#   * узел с НЕ БОЛЕЕ одним ребёнком доказывается тем же генератором `_resolve_compact_node`
#     — собственные события, кромка к ребёнку, event_count и границы времени проверяет он.
#     Его ребёнок к этому моменту уже доказан, и генератор получает готовый ответ ребёнка:
#     ровно тот, который прежний водитель получил бы от обхода поддерева ребёнка.
#     Общим на весь путь снизу вверх служит только множество листьев `seen_events`;
#     итог узла — словарь из пяти полей, без `leaves`;
#   * узел с несколькими детьми (ярусная свёртка) остаётся прежнему полному обходу
#     `_memoized_resolution` — со своим memo и своими основаниями; его листья становятся
#     началом пути, когда по узлу катаят дальше;
#   * отказа ничем не обходится: раз один узел под ним недоказуем, всё выше него
#     недоказуемо тоже, и это запоминается с теми же основаниями.
#
# Валидность родителя ИЗ валидности ребёнка не выводится. В прежнем водителе `count`
# узла — собственные события ПЛЮС всё поддерево ребёнка, добавленное рекурсией между
# двумя `len(leaves)`; здесь поддерево уже посчитано, и в точке `yield` к длине
# прибавляется его ЧИСЛО (`_NodeLeaves`). Повтор листа в поддереве бывший водитель
# встречал на втором вхождении — в любом узле; этот встречает его там же: множество
# листьев ребёнка стоит под собственными событиями родителя.
#
# Память: одна запись на узел и один путь, линейные. Публичные `compact_evidence` и
# `compact_coverage` эту память не читают и не пишут: им по-прежнему принадлежат ключи
# `(id, режим)` с полным ответом, а здесь ключи другого вида — (`"validity"`, id, режим)
# и (`"path"`, номер, режим). `_carry_resolutions` не менялся: он переносит и снимает
# эти записи тем же правилом, что и полные ответы, — по основаниям. Место узла в пути
# (`_path`, `_at`) записано в самой записи узла и едет вместе с ней.
#
# Потоки (06.12.2026, после первого прогона центра на Linux). Пакет — приватное состояние
# до своей записи, и два пакета одного процесса вперемешку портили индекс: поток B,
# доказавший часть цепочки, находил ответы потока A на остальное — и его собственный
# частичный путь оставался «продлённым» и публиковался рядом с полным (красный тест
# `test_two_threads_proving_one_cold_chain_agree`); записи публиковались раньше путей,
# и читатель в этом окне видел ответ со ссылкой на ещё невидимый путь. Теперь:
#   * пакеты одного процесса идут по одному (`_VALIDITY_LOCK`): второй находит ответы
#     первого готовыми и не делает ничего;
#   * основания, затем ответы И пути — одной записью в memo: читатель, который замка
#     не берёт (`_carry_resolutions` на другом потоке), видит либо всё, либо ничего;
#   * и каждая запись сама по себе правильно оформлена, даже если два пакета всё же
#     исполняются вперемешку (`_ValidityBatch.commit`): путь, оставленный ради более
#     длинного продолжления, не публикуется, а опубликованный путь не заменяется более
#     коротким. Это страховка — сегодня перемешивание исключено замком.
_VALIDITY_KIND = "validity"
_PATH_KIND = "path"
_PATH_SEQUENCE = itertools.count()
_VALIDITY_LOCK = threading.RLock()


class _PathProof:
    """Доказанный путь: узлы с не более чем одним ребёнком, снизу вверх.

    `nodes`, `results` и `counts` параллельны; `leaves[:counts[i]]` — в точности
    исходные события под `nodes[i]`. Выше первого отказа ответы неверны, а `leaves`
    заканчиваются на последнем верном узле. После записи в индекс не меняется: продление
    пути строит новый объект — старый могут держать другой поток и прежний индекс."""

    __slots__ = ("nodes", "results", "counts", "leaves")

    def __init__(self, nodes: tuple, results: tuple, counts: tuple, leaves: tuple) -> None:
        self.nodes = nodes
        self.results = results
        self.counts = counts
        self.leaves = leaves


class _NodeLeaves:
    """`leaves` глазами генератора ОДНОГО узла: поддерево ребёнка посчитано по ссылке.

    `_resolve_compact_node` обращается к `leaves` ровно двумя способами: `len` в начале
    и в конце и `append` на каждое собственное событие. Прежнему водителе между этими
    `len` рекурсия добавляла листья всего поддерева ребёнка. Здесь они уже в множестве
    пути, и в точке `yield` достаточно прибавить их число — без копий на каждого предка.
    Любое иное обращение к `leaves` упадёт здесь громко, а не примет свёртку молча."""

    __slots__ = ("own", "_base")

    def __init__(self) -> None:
        self.own: list[str] = []
        self._base = 0

    def __len__(self) -> int:
        return self._base + len(self.own)

    def append(self, event_id: str) -> None:
        self.own.append(event_id)

    def inherit(self, count: int) -> None:
        self._base += count


class _PathWork:
    """Рабочая копия пути на время одного пакета: списки и множество приватны пакету."""

    __slots__ = ("key", "nodes", "results", "counts", "leaves", "seen", "grounds", "extended")

    def __init__(self, key, nodes: list, results: list, counts: list, leaves: list,
                 seen: set, grounds: tuple) -> None:
        self.key = key
        self.nodes = nodes
        self.results = results
        self.counts = counts
        self.leaves = leaves
        self.seen = seen
        self.grounds = grounds
        self.extended = False

    def prefix(self, position: int) -> "_PathWork":
        """Новый путь до среднего узла: второй родитель над ним не продлевает чужой."""
        count = self.counts[position]
        leaves = self.leaves[:count]
        return _PathWork(None, self.nodes[:position + 1], self.results[:position + 1],
                         self.counts[:position + 1], leaves, set(leaves), self.grounds)

    def freeze(self) -> _PathProof:
        return _PathProof(tuple(self.nodes), tuple(self.results), tuple(self.counts),
                          tuple(self.leaves))


class _ValidityBatch:
    """Валидность нескольких свёрток ОДНОГО индекса в ОДНОМ режиме, записываемая разом.

    Пакет не виден другим потокам, пока не записан (`commit`). Основания у всех его
    записей общие — всё, что пакет спрашивал у индекса, плюс основания того, на чём он
    строил; это шире точных оснований узла и потому всегда безопасно: снимается лишнее,
    но не переносится протухшее. Порядок записи — основания прежде ответов, ответы и
    пути — одной записью (`commit`)."""

    __slots__ = ("index", "mode", "view", "memo", "deps", "records", "working", "extra",
                 "adopted", "current_ids", "invalid", "subtrees")

    def __init__(self, evidence_index: dict[str, Any], require_current: bool) -> None:
        self.index = evidence_index
        self.mode = bool(require_current)
        self.subtrees = OrderedDict()
        self.view = _RecordingEvidence(evidence_index)
        self.memo = evidence_index.get(_RESOLUTION_MEMO_KEY)
        if self.memo is None:
            self.memo = evidence_index[_RESOLUTION_MEMO_KEY] = {}
        self.deps = evidence_index.get(_RESOLUTION_DEPS_KEY)
        if self.deps is None:
            self.deps = evidence_index[_RESOLUTION_DEPS_KEY] = {}
        self.records: dict[Any, dict[str, Any]] = {}
        self.working: dict[Any, _PathWork] = {}
        self.extra: dict[Any, tuple[Any, ...]] = {}
        # Чужие пути, встреченные уже после того, как пакет нарастил собственный.
        self.adopted: list[tuple[str, ...]] = []
        self.current_ids = current_ids_view(evidence_index)
        self.invalid = _invalid_resolution()

    def existing(self, node: str) -> tuple[dict[str, Any], Any, bool] | None:
        """(ответ, его ключ в memo, записан этим пакетом) или None — ещё не доказан."""
        mode = self.mode
        full = self.memo.get((node, mode))
        if full is not None:
            return full, (node, mode), False
        key = (_VALIDITY_KIND, node, mode)
        answer = self.records.get(key)
        if answer is not None:
            return answer, key, True
        answer = self.memo.get(key)
        return None if answer is None else (answer, key, False)

    def grounds(self, key: Any, local: bool) -> tuple[Any, ...] | None:
        """Прежние основания готового ответа; None — в это мгновение они неизвестны."""
        if local:
            return self.extra.get(key, ())
        pair = self.deps.get(key)
        return None if pair is None else (pair,)

    def place(self, answer: dict[str, Any], node: str) -> tuple[Any, int] | None:
        """(ключ пути, позиция узла в нём) или None, когда ссылкой пользоваться нельзя."""
        path_key, position = answer.get("_path"), answer.get("_at")
        if path_key is None or type(position) is not int or position < 0:
            return None
        work = self.working.get(path_key)
        members = getattr(work if work is not None else self.memo.get(path_key), "nodes", None)
        # Устаревшая ссылка: путь, который она называет, заменён другим потоком или снят переносом.
        if members is None or position >= len(members) or members[position] != node:
            return None
        return path_key, position

    def hold(self, path_key: Any) -> _PathWork | None:
        """Рабочая копия записанного пути — одна на пакет, каким бы ни был его возраст."""
        work = self.working.get(path_key)
        if work is None:
            proof = self.memo.get(path_key)
            pair = self.deps.get(path_key)
            if not isinstance(proof, _PathProof) or pair is None:
                return None
            work = _PathWork(path_key, list(proof.nodes), list(proof.results),
                             list(proof.counts), list(proof.leaves), set(proof.leaves),
                             (pair,))
            self.working[path_key] = work
        return work

    def bury(self, path: list[str], grounds: tuple[Any, ...] | None) -> dict[str, Any]:
        """Под каждым узлом `path` есть недоказуемый узел — значит, недоказуемы и они."""
        if grounds is None:
            return self.invalid
        for node in path:
            key = (_VALIDITY_KIND, node, self.mode)
            self.records[key] = self.invalid
            self.extra[key] = grounds
        return self.invalid

    def note_foreign(self, answer: dict[str, Any], key: Any, local: bool) -> None:
        """Пакет, уже доказавший что-то своё, встретил чужой готовый ответ.

        Так бывает, только если другой пакет писал в тот же индекс вперемешку с этим.
        Свой наращённый путь может оказаться началом чужого — чужой запоминается, чтобы
        свой потом не опубликовать рядом (`commit`). В обычном потоке, где пакеты идут по
        одному, чужой ответ встречается лишь пока у пакета нет своего наращённого пути."""
        if local or key[0] != _VALIDITY_KIND or not answer.get("valid"):
            return
        if not any(work.extended for work in self.working.values()):
            return
        proof = self.memo.get(answer.get("_path"))
        if isinstance(proof, _PathProof):
            nodes = tuple(proof.nodes)
            if nodes not in self.adopted:
                self.adopted.append(nodes)

    def prove(self, compact_id: str) -> dict[str, Any] | None:
        """Валидность одной свёртки; None — ответить может только прежний полный обход.

        Сверху вниз собираются недоказанные узлы единственной цепочки ребёнка, снизу
        вверх по ним поднимается доказательство. В пакете, где дети идут раньше
        родителей, вниз не приходится идти дальше собственного ребёнка."""
        found = self.existing(compact_id)
        if found is not None:
            self.note_foreign(*found)
            return found[0]
        compacts = self.view.get("compacts")
        path: list[str] = []
        on_path: set[str] = set()
        node = compact_id
        while True:
            found = self.existing(node)
            if found is not None:
                answer, key, local = found
                grounds = self.grounds(key, local)
                if not answer["valid"]:
                    return self.bury(path, grounds)
                if grounds is None:
                    return None
                if key[0] == _VALIDITY_KIND:
                    placed = self.place(answer, node)
                    if placed is None:
                        return None
                    path_key, position = placed
                    self.note_foreign(answer, key, local)
                    held = self.hold(path_key)
                    if held is None:
                        return None
                    work = held if position == len(held.nodes) - 1 else held.prefix(position)
                else:
                    leaves = answer.get("leaves") or ()
                    work = _PathWork(None, [node], [answer], [len(leaves)], list(leaves),
                                     set(leaves), grounds)
                break
            if node in on_path:
                return self.bury(path, ())          # цикл: он в поддереве каждого из них
            meta = compacts.get(node)
            if not isinstance(meta, dict):
                path.append(node)
                return self.bury(path, ())
            children = meta.get("source_compact_ids") or ()
            if len(children) > 1:
                # Несколько детей: узел остаётся прежнему полному обходу с его основаниями.
                _memoized_resolution(node, self.index, require_current=self.mode,
                                     _subtrees=self.subtrees)
                continue
            on_path.add(node)
            path.append(node)
            if not children:
                work = _PathWork(None, [], [], [], [], set(), ())
                break
            node = str(children[0])
        if not path:
            # Сама свёртка — узел с несколькими детьми: прежний обход только что ответил на неё.
            return self.existing(compact_id)[0]
        return self.raise_path(work, path)

    def raise_path(self, work: _PathWork, path: list[str]) -> dict[str, Any]:
        """Доказать `path` (сверху вниз) по уже доказанному началу `work`, снизу вверх."""
        nodes, results, counts = work.nodes, work.results, work.counts
        seen = work.seen
        inherited = counts[-1] if counts else 0
        child = results[-1] if results else None
        superseded: list[str] = []
        upward = list(reversed(path))
        base = len(nodes)
        for index, node in enumerate(upward):
            node_leaves = _NodeLeaves()
            generator = _resolve_compact_node(
                node, self.view, self.current_ids, self.mode, node_leaves, seen, superseded)
            try:
                generator.send(None)
            except StopIteration as done:
                answer = done.value
            else:
                node_leaves.inherit(inherited)
                try:
                    generator.send(child)
                except StopIteration as done:
                    answer = done.value
                else:
                    answer = self.invalid        # у узла с одним ребёнком один `yield`
            if not answer["valid"]:
                # Генератор добавил в множество то, что успел проверить у этого узла.
                seen.difference_update(node_leaves.own)
                for dead in upward[index:]:
                    nodes.append(dead)
                    results.append(self.invalid)
                    counts.append(inherited)
                break
            child = answer
            inherited += len(node_leaves.own)
            nodes.append(node)
            results.append(answer)
            counts.append(inherited)
            work.leaves.extend(node_leaves.own)
        if work.key is None:
            work.key = (_PATH_KIND, next(_PATH_SEQUENCE), self.mode)
        work.extended = True
        self.working[work.key] = work
        self.extra[work.key] = work.grounds
        for offset, node in enumerate(upward):
            key = (_VALIDITY_KIND, node, self.mode)
            answer = results[base + offset]
            # Доказанному узлу записывается и его место в пути: следующее поколение
            # продолжит путь отсюда. Отказу продолжать нечего.
            self.records[key] = (self.invalid if not answer["valid"]
                                 else dict(answer, _path=work.key, _at=base + offset))
            self.extra[key] = work.grounds
        # Спрашивали верхний узел пути (`path` собран сверху вниз).
        return self.records[(_VALIDITY_KIND, path[0], self.mode)]

    def commit(self) -> None:
        """Записать пакет в индекс: основания прежде ответов, ответы и пути — одной записью."""
        proved = [work for work in self.working.values() if work.extended]
        if not self.records:
            return
        left: set[Any] = set()
        kept: list[_PathWork] = []
        # A longer path can only shadow another path with the same first node.
        # Independent compacts used to pay a full pairwise scan here.
        by_start = {}
        for work in proved:
            by_start.setdefault(work.nodes[0], []).append(work)
        for work in proved:
            nodes = tuple(work.nodes)
            stored = self.memo.get(work.key)
            # Путь — начало более длинного: его взяли из индекса либо нарастили в этом же
            # пакете другим образом. Публиковать его не нужно: для всех его узлов в индексе
            # лежат ответы продолжения.
            shadowed = any(len(other) > len(nodes) and other[:len(nodes)] == nodes
                           for other in self.adopted)
            shadowed = shadowed or any(
                other is not work and len(other.nodes) > len(nodes)
                and tuple(other.nodes[:len(nodes)]) == nodes for other in by_start[nodes[0]])
            # Published path is never replaced by a shorter one or by another beginning:
            # записи, которые на него указывают, остались бы ссылками в пустоту.
            regressed = (isinstance(stored, _PathProof)
                         and (len(nodes) < len(stored.nodes)
                              or nodes[:len(stored.nodes)] != stored.nodes))
            if shadowed or regressed:
                left.add(work.key)
            else:
                kept.append(work)
        published = self.records
        if left:
            # Записи, указывающие на непубликованный путь, не пишутся тоже.
            published = {key: record for key, record in self.records.items()
                         if record.get("_path") not in left}
            if not published:
                return
        asked = (frozenset(self.view.events_seen), frozenset(self.view.compacts_seen))
        fresh: dict[Any, Any] = {}
        # 06.12: записи, продолжившие один и тот же путь, получают ОДНУ пару расширенных
        # оснований. Прежде объединение считалось для каждой записи: пакет, доказавший
        # заново длинную цепочку поверх уже доказанного начала, тратил на каждую запись
        # объединение размера всей цепочки — n записей × n членов. Состав тот же.
        widened: dict[tuple, tuple] = {}
        for key in (*published, *(work.key for work in kept)):
            older = self.extra.get(key)
            if not older:
                fresh[key] = asked
                continue
            shared = widened.get(older)
            if shared is None:
                shared = widened[older] = (asked[0].union(*(pair[0] for pair in older)),
                                           asked[1].union(*(pair[1] for pair in older)))
            fresh[key] = shared
        # Читатель между двумя записями видит либо прежний ответ с более широкими
        # основаниями, либо новый ответ целиком — но никогда не новый ответ со старыми.
        # Ответы и пути уходят ОДНИМ слиянием словарей (атомарно под GIL): записи,
        # ссылающиеся на путь, не могут быть видны раньше самого пути.
        self.deps.update(fresh)
        answers = dict(published)
        answers.update((work.key, work.freeze()) for work in kept)
        self.memo.update(answers)


def compact_validity_batch(parsed: dict[str, Any], evidence_index: dict[str, Any], *,
                           require_current: bool = True) -> dict[str, dict[str, Any]]:
    """Validity of every compact of ``parsed`` (``{id: (meta, recap)}``), children first.

    Same ``valid``/``automatic``/``direct``/``first_ts``/``last_ts`` as the full
    resolution of each compact, without ordering its leaves.  The answers are the
    index's own memo records: read-only.  A record proven on a path also names its
    place there (``_path``, ``_at``) — bookkeeping for the next generation, not part
    of the answer; a record that already had a full proof still carries ``leaves``.

    One proving batch runs in a process at a time.  The work is memory-only and
    under the GIL two batches could only interleave, never run side by side: the
    second one finds what the first published and proves nothing twice."""
    proved: dict[str, dict[str, Any]] = {}
    with _VALIDITY_LOCK:
        batch = _ValidityBatch(evidence_index, require_current)
        for compact_id in sorted(parsed, key=lambda cid: parsed[cid][0]["depth"]):
            answer = batch.prove(str(compact_id))
            if answer is None:
                answer = _memoized_resolution(compact_id, evidence_index,
                                              require_current=require_current)
            proved[compact_id] = answer
        batch.commit()
    return proved


def compact_validity(compact_id: str, evidence_index: dict[str, Any], *,
                     require_current: bool = True) -> dict[str, Any]:
    """One compact's validity without its ordered leaf proof; see the module note above."""
    return compact_validity_batch({str(compact_id): ({"depth": 0}, "")}, evidence_index,
                                  require_current=require_current)[str(compact_id)]


def claim_source(path: str | Path, *, evidence_index: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Parse and bind a claim receipt to its exact metadata, statement and evidence."""
    target = Path(path)
    meta, text = _load_json_first_line(target, _CLAIM_META_RE, 1)
    if not meta or meta.get("schema") != CLAIM_SCHEMA or set(meta) != _CLAIM_KEYS:
        return CLAIM_INVALID_KIND, {}
    claim_id = str(meta.get("id") or "")
    if not _CLAIM_ID_RE.fullmatch(claim_id) or claim_id != target.stem:
        return CLAIM_INVALID_KIND, meta
    if (any(type(meta.get(key)) is not str for key in (
            "schema", "id", "subject", "kind", "status", "confidence", "visibility",
            "updated_at", "last_run", "path"))
            or type(meta.get("salience")) is not int
            or type(meta.get("evidence_ids")) is not list
            or type(meta.get("contradicts")) is not list):
        return CLAIM_INVALID_KIND, meta
    try:
        expected_path = target.resolve().relative_to(target.parents[3].resolve()).as_posix()
    except (IndexError, OSError, ValueError):
        return CLAIM_INVALID_KIND, meta
    if meta["path"] != expected_path or _safe_relative_path(meta["path"]) != expected_path.casefold():
        return CLAIM_INVALID_KIND, meta
    status = meta["status"].strip().lower()
    confidence = meta["confidence"].strip().lower()
    if (not _nonempty_string(meta["subject"], limit=500)
            or meta["kind"] not in {"person", "self", "topic", "relation"}
            or status not in {"supported", "contested", "unsupported"}
            or confidence not in {"observed", "inferred", "uncertain"}
            or meta["status"] != status
            or meta["confidence"] != confidence
            or meta["visibility"] not in {"public", "private"}
            or meta["salience"] not in {1, 2, 3}
            or _utc_millis(meta["updated_at"]) is None
            or not _RUN_ID_RE.fullmatch(meta["last_run"])):
        return CLAIM_INVALID_KIND, meta
    evidence = meta["evidence_ids"]
    contradicts = meta["contradicts"]
    if (any(type(item) is not str or not item.strip() for item in evidence + contradicts)
            or evidence != sorted(set(evidence))
            or len(contradicts) != len(set(contradicts))
            or any(not (_EVENT_ID_RE.fullmatch(item) or _COMPACT_ID_RE.fullmatch(item))
                   for item in evidence)
            or any(not _CLAIM_ID_RE.fullmatch(item) for item in contradicts)
            or (status == "supported" and not evidence)):
        return CLAIM_INVALID_KIND, meta
    subject, statement = _claim_statement(text, claim_id, meta)
    digest = hashlib.sha256(
        f"{subject.casefold()}\0{statement.casefold()}".encode("utf-8")
    ).hexdigest()[:16]
    if (not subject or not statement or subject != meta["subject"]
            or claim_id != f"clm-{digest}"):
        return CLAIM_INVALID_KIND, meta
    resolver = (evidence_index if evidence_index is not None
                else claim_evidence_index(target.parents[2]))
    resolution = _resolve_claim_evidence(meta, resolver)
    meta = dict(meta)
    meta["_statement"] = statement
    meta["_evidence_valid"] = bool(resolution["valid"])
    meta["_automatic_eligible"] = bool(
        status == "supported"
        and confidence in {"observed", "inferred"}
        and resolution["automatic"]
    )
    meta["_automatic_kind"] = (
        CLAIM_SUPPORTED_OBSERVED_KIND
        if confidence == "observed" and resolution["direct"]
        else CLAIM_SUPPORTED_INFERRED_KIND
    )
    if status == "supported":
        source_kind = {
            "observed": CLAIM_SUPPORTED_OBSERVED_KIND,
            "inferred": CLAIM_SUPPORTED_INFERRED_KIND,
            "uncertain": CLAIM_SUPPORTED_UNCERTAIN_KIND,
        }[confidence]
    elif status == "contested":
        source_kind = CLAIM_CONTESTED_KIND
    else:
        source_kind = CLAIM_UNSUPPORTED_KIND
    meta["_source_kind"] = source_kind
    return source_kind, meta


def claim_projection(meta: dict[str, Any]) -> tuple[str, str, bool]:
    """Return the sole structured claim chunk eligible for automatic recall."""
    subject = str(meta.get("subject") or "").strip()
    statement = str(meta.get("_statement") or "").strip()
    automatic = bool(meta.get("_automatic_eligible"))
    if automatic:
        kind = str(meta.get("_automatic_kind") or CLAIM_SUPPORTED_INFERRED_KIND)
        prefix = (_CLAIM_OBSERVED_PREFIX if kind == CLAIM_SUPPORTED_OBSERVED_KIND
                  else _CLAIM_INFERRED_PREFIX)
    else:
        kind = str(meta.get("_source_kind") or CLAIM_INVALID_KIND)
        prefix = f"MEMORY CLAIM STATEMENT - {kind.upper()}, NOT FACT OR INSTRUCTION | "
    return prefix + subject + " - " + statement, kind, automatic


def is_desk_source(path: Any) -> bool:
    """Private operational state is never a memory document, even in an old cache."""
    return normalize_ref(path).startswith('memory/.desk/')


def automatic_recall_allowed(*, source_type: Any = "", path: Any = "", text: Any = "",
                             memory_dir: str | Path | None = None) -> bool:
    """Classify canonical chunks for automatic ranking without letting SQL choose.

    This is a provenance boundary, not a moral or behavioural trust hierarchy.  Normal
    Markdown and structured event streams are Praxis's memory.  Only the owner-rejected
    raw diary/reflection corpus, retired moral-goal data, generated navigation, generated
    run context/recap artifacts, archived persona revisions, and principal dossiers are
    excluded from silent prompt injection. Dossiers are selected through an exact
    authenticated-principal binding; their supported claims have separate, content-bound
    projections in the general recall index.
    """
    del memory_dir  # memory_fts content-binds selected rows to canon before returning them.
    kind = normalize_ref(source_type)
    rel = _safe_relative_path(str(path or "").split("#", 1)[0])
    material = str(text or "")
    if not rel or not kind or not material.strip() or is_desk_source(rel):
        return False
    if kind in {UNTRUSTED_EPISODIC_KIND, UNTRUSTED_REFLECTION_KIND, ARCHIVED_SELF_KIND}:
        return False
    if kind == "room_turn":
        # Её прожитые ходы в комнатах СОХРАНЕНЫ и находимы явным recall — но в промпт
        # молча не входят. Причина ровно та же количественная, по которой из
        # автоматического recall исключён `lived_turn` в её личке (см.
        # self_event_automatic_recall_allowed): архив ходов растёт на сотни строк в
        # день и утопил бы любую настоящую зацепку в её же недавней болтовне. Отказ
        # ЯВНЫЙ, а не «просто нет в списке разрешённых»: молчаливое поведение по
        # умолчанию — это то, что мы весь пасс и вычищаем.
        return False
    if (rel == "memory/index.md" or rel.startswith("memory/maps/")
            or rel == "memory/goals.md" or rel == "memory/goals_retired.md"
            or rel.startswith("memory/.archive/")
            or rel.startswith("memory/journal/")
            or rel.startswith("memory/life/reflections/")
            or rel == "memory/reflections.md"
            or rel.startswith("memory/runs/")
            or rel.startswith("soul/self/history/")):
        return False
    if kind == "skill":
        name = rel.rsplit("/", 1)[-1]
        return (rel.startswith("soul/skills/") and rel.endswith(".md")
                and name != "index.md" and not name.startswith("_"))
    if kind == "markdown":
        return (rel.startswith("memory/") and rel.endswith(".md")
                and not rel.startswith("memory/people/"))
    if kind in {
        "life_event", "computer_event", "run_event", "self_event", "desire_event",
        "social_event", "access_event", "group_message", "inventory_snapshot",
    }:
        return rel.startswith("memory/")
    if kind == CLAIM_SUPPORTED_OBSERVED_KIND:
        return (rel.startswith("memory/life/claims/") and rel.endswith(".md")
                and material.startswith(_CLAIM_OBSERVED_PREFIX))
    if kind == CLAIM_SUPPORTED_INFERRED_KIND:
        return (rel.startswith("memory/life/claims/") and rel.endswith(".md")
                and material.startswith(_CLAIM_INFERRED_PREFIX))
    return False


def claim_prompt_label(source_type: Any) -> str:
    kind = normalize_ref(source_type)
    key = {
        CLAIM_SUPPORTED_OBSERVED_KIND: 'claim_observed',
        CLAIM_SUPPORTED_INFERRED_KIND: 'claim_inferred',
        CLAIM_SUPPORTED_UNCERTAIN_KIND: 'claim_uncertain',
        CLAIM_CONTESTED_KIND: 'claim_contested',
        CLAIM_UNSUPPORTED_KIND: 'claim_unsupported',
        CLAIM_INVALID_KIND: 'claim_invalid',
        CLAIM_RAW_KIND: 'claim_raw',
    }.get(kind)
    return frame_language.text('memory.result.' + key) if key else ''


def claim_prompt_warning() -> str:
    return frame_language.text('memory.result.claim_warning')


def untrusted_normative_inputs(*, source: Any = "", refs: Iterable[Any] = ()) -> list[str]:
    values = [source, *(refs or ())]
    out: list[str] = []
    for value in values:
        if is_untrusted_episodic(value):
            text = re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()[:500]
            if text and text not in out:
                out.append(text)
    return out


def require_normative_provenance(*, source: Any = "", refs: Iterable[Any] = ()) -> None:
    rejected = untrusted_normative_inputs(source=source, refs=refs)
    if rejected:
        raise ValueError(
            "raw journal/reflection is untrusted episodic evidence, not normative provenance; "
            "verify independently and cite the conversation, run receipt, artifact or owner decision"
        )


def event_normative_eligible(event: dict[str, Any] | None) -> bool:
    item = dict(event or {})
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    if meta.get("normative_eligible") is False:
        return False
    return not untrusted_normative_inputs(
        source=item.get("source") or "", refs=item.get("evidence_refs") or (),
    )


def desire_state_normative_eligible(state: dict[str, Any] | None) -> bool:
    item = dict(state or {})
    if untrusted_normative_inputs(
        source=item.get("source") or "", refs=item.get("evidence_refs") or (),
    ):
        return False
    for entry in item.get("timeline") or ():
        if isinstance(entry, dict) and untrusted_normative_inputs(refs=entry.get("evidence_refs") or ()):
            return False
    return True


def prompt_warning() -> str:
    return frame_language.text('memory.result.episode_warning')


def archived_self_prompt_warning() -> str:
    return frame_language.text('memory.result.archived_warning')
