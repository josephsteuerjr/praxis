"""PASS 19: append-only life journal, provenance compacts and 50↔100 hot memory.

Markdown is the canonical interpreted layer; JSONL is the append-only evidence spine.
``memory/.state/life`` holds derived cursors and quarantined, unproved state-only
content that rebuilds must retain. No SQLite or vector store is required.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Callable, Iterable

import frame_language
import memory_provenance
import forks_runtime
from self_model import FileLock
from forge_runtime import atomic_json as _atomic_json

log = logging.getLogger("praxis-life")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
MEM_DIR = BASE / "memory"
LIFE_DIR = MEM_DIR / "life"
EVENTS_DIR = LIFE_DIR / "events"
COMPACTS_DIR = LIFE_DIR / "compacts"
EPISODES_DIR = LIFE_DIR / "episodes"
CLAIMS_DIR = LIFE_DIR / "claims"
PATCHES_DIR = LIFE_DIR / "patches"
REFLECTIONS_DIR = LIFE_DIR / "reflections"
STATE_DIR = MEM_DIR / ".state" / "life"
# Сколько идентификаторов показывать в описи долга ремонта. Урезание всегда названо
# флагом `sample_truncated`: нижняя граница не имеет права читаться как точное число.
_REFRESH_SAMPLE = 20
# Один ручной запуск ремонта не должен превращаться в неограниченную модельную
# миграцию. Это hard cap публичного API/CLI, а не настройка фонового scheduler-а.
_REFRESH_MAX_CHUNKS = 8
_COMPACT_REFRESH_SCHEMA = "praxis.life.compact_refresh.v2"
_COMPACT_REFRESH_META_KEYS = frozenset({
    "schema", "group_id", "coverage_root_ids", "stale_compact_ids",
    "logical_target_count", "logical_target_ids_sha256", "target_event_count",
    "target_event_ids_sha256", "replacement_compact_ids",
})
LEGACY_SUMMARIES_DIR = MEM_DIR / ".summaries"
DIALOGUES_DIR = MEM_DIR / "dialogues"

# 25.09, слово владельца: «100 сообщений максимум — это кошмар… я же ясно говорил — 150–250».
# Умолчания личек 50/100/125 → 150/250/300 (потолок токенов 24 000 → 40 000, чтобы окно не
# сворачивалось раньше по токенам); комнаты — ниже, свои.
HOT_LO = max(2, int(os.getenv("PRAXIS_HOT_LO", "150") or 150))
HOT_HI = max(HOT_LO + 1, int(os.getenv("PRAXIS_HOT_HI", "250") or 250))
HOT_HARD_HI = max(HOT_HI + 1, int(os.getenv("PRAXIS_HOT_HARD_HI", "300") or 300))
HOT_TOKEN_CAP = max(1000, int(os.getenv("PRAXIS_HOT_TOKEN_CAP", "40000") or 40000))
# 25.09, слово владельца: «нужно как следует поднять горячий контекст комнаты». Пороги
# горячего окна для КОМНАТ — свои. Лента эпохи начинается с якоря последней свёртки,
# и при 50/100 после каждой свёртки у неё оставалось ~50 строк — несколько часов
# AbstractDL; всё, что раньше, ехало только сводкой, а та резалась до 12 000 знаков.
# Замер 25.09 (ход 11:30 в AbstractDL): 90 строк ленты ≈ 17 тыс. знаков, то есть 400
# строк ≈ 75 тыс. знаков / ~20 тыс. токенов — потолок токенов комнаты поднят под это.
# Личка остаётся на прежних порогах: там другой кадр (v6-поток) и другой темп.
GROUP_HOT_LO = max(2, int(os.getenv("PRAXIS_GROUP_HOT_LO", "250") or 250))
GROUP_HOT_HI = max(GROUP_HOT_LO + 1, int(os.getenv("PRAXIS_GROUP_HOT_HI", "400") or 400))
GROUP_HOT_HARD_HI = max(GROUP_HOT_HI + 1,
                        int(os.getenv("PRAXIS_GROUP_HOT_HARD_HI", "500") or 500))
GROUP_HOT_TOKEN_CAP = max(1000, int(os.getenv("PRAXIS_GROUP_HOT_TOKEN_CAP", "64000") or 64000))
# 12.09, КЕАТ 17.08: лента разговора в кадре — ≤ TAPE_CHARS знаков; вытесненное уходит в
# компакт (сводку) тем же сворачиванием, что и раньше, только порог — в знаках ленты, а
# не только в числе сообщений и токенах. Замер ядра 12.09: лента в личке владельца —
# 43,5 тыс. знаков при договорённых 5 500. 0 — выключено (прежние пороги).
# TAPE_KEEP — какую долю потолка оставлять горячей после свёртки, чтобы не сворачивать
# на каждом сообщении.
TAPE_CHARS = max(0, int(os.getenv("PRAXIS_TAPE_CHARS", "5500") or 0))
# 13.09: потолок ленты ГРУППЫ — отдельный рычаг. Ночь 12→13.09 в комнате на тысячу
# человек: общий TAPE_CHARS=5500 дал 10 сообщений за 19 минут вместо 181 за 20 часов, и
# агент час искал по дому собственную работу. Контракт T писался под личку с
# одним говорящим; лента комнаты — это и есть разговор. 0 (умолчание) — потолок комнаты
# (`context_summary_chars`), без давления свёртки по знакам.
GROUP_TAPE_CHARS = max(0, int(os.getenv("PRAXIS_GROUP_TAPE_CHARS", "0") or 0))
# ⚠ 21.09.2026. Потолок 4000 резал сводку на середине фразы ровно так же, как 1600 в
# сентябре: замер на живом дереве — обрывы на 10 557, 10 193 и 10 042 знаках подряд
# («это НЕ законченная фраза»), то есть модель упиралась в потолок, а не размышляла:
# роль стоит на усилии `low`. Оборванный JSON не разбирается, `_model_compact`
# возвращает {} — и место сворачивается запасной выжимкой с меткой degraded. Так в её
# памяти набралось 684 обрубка из 4908 свёрток, 601 из них 10–12 сентября.
COMPACT_MAX_TOKENS = max(800, int(os.getenv("PRAXIS_COMPACT_MAX_TOKENS", "12000") or 12000))
# Второй заход при обрыве потолком: молча подменять сводку механической выжимкой нельзя.
COMPACT_RETRY_MAX_TOKENS = max(COMPACT_MAX_TOKENS,
                               int(os.getenv("PRAXIS_COMPACT_RETRY_MAX_TOKENS", "20000") or 20000))
TAPE_KEEP = min(0.95, max(0.2, float(os.getenv("PRAXIS_TAPE_KEEP", "0.6") or 0.6)))


def is_group_place(place: str | int) -> bool:
    """Место группы — отрицательный telegram id (супергруппы -100…, чаты -…)."""
    return str(place or "").strip().startswith("-")


def tape_chars_for(place: str | int) -> int:
    """Потолок ленты в знаках для места: группе — свой рычаг, личке — TAPE_CHARS."""
    return GROUP_TAPE_CHARS if is_group_place(place) else TAPE_CHARS


def hot_bounds(place: str | int | None) -> tuple[int, int, int, int]:
    """(lo, hi, hard_hi, token_cap) горячего окна для места: комнате — свои пороги (25.09).

    Читается при каждом вызове, а не при импорте: стенды подменяют HOT_* на модуле, и
    план обязан видеть подмену. `None`/личка — прежние HOT_*.
    """
    if place is not None and is_group_place(place):
        return GROUP_HOT_LO, GROUP_HOT_HI, GROUP_HOT_HARD_HI, GROUP_HOT_TOKEN_CAP
    return HOT_LO, HOT_HI, HOT_HARD_HI, HOT_TOKEN_CAP


# 25.09, слово владельца: «минимум 150, при 250 или 400 свёртка — отдельная задача, которая ей
# ПРЕДЛАГАЕТСЯ». Мягкий порог (число строк на границе эпизода) больше не сворачивает сам:
# пишется предложение (`memory/.state/fold_offers.json`), его видит кадр (STATE, ярлык
# fold_offers) и снимает только авторская рука `memory_compact(prepare/fold)`. Жёсткие
# поводы — потолок токенов/знаков и HARD_HI — повышают срочность и выбирают hot раньше
# исторического refresh, но не вызывают другого автора. Старый рычаг PRAXIS_FOLD_OFFER
# не возвращает фонового автора.
_FOLD_OFFERS = MEM_DIR / ".state" / "fold_offers.json"


def fold_offer_enabled() -> bool:
    return (os.getenv("PRAXIS_FOLD_OFFER") or "on").strip().lower() not in (
        "off", "0", "no", "false")


def _never_foldable(row: dict) -> bool:
    """Строка, которую не возьмёт НИКАКАЯ свёртка: индекс доказательств её не принимает
    (`unprovable`) или это карантинная старая редакция (`state_residual`)."""
    return bool(row.get("unprovable") or row.get("state_residual"))


def _row_tokens(row: dict) -> int:
    if row.get("state_residual"):
        return estimate_tokens(row.get("line", ""))
    return int(row.get("tokens") or estimate_tokens(row.get("line", "")))


def _fold_pressure(hot: list[dict], *, place: str | int | None,
                   tape_chars: int | None = None, tier_due: bool = False,
                   force: bool = False) -> dict:
    """Typed pressure facts for the frame; selection and authorship stay separate.

    Издание, 03.12.2026 (адверсарное ревью): предел, который ДЕРЖАТ строки, не берущиеся
    НИ ОДНОЙ свёрткой, называется `unrelievable` и жёстким давлением НЕ считается. В живом
    Праксис такие строки считаются как все: там сообщение Telegram не бывает длиннее лимита,
    и строка, которой не принимает индекс доказательств (длиннее 20 000 знаков), почти
    невозможна. В окно десктопа вставляют текст любой длины, и такая строка остаётся в кольце
    навсегда: предложение, которое авторская свёртка не снимет, — нота «жёсткое давление» в
    каждом ходе и `hard_hot_no_selectable_prefix` на каждую попытку. Пример: в личку
    постороннего (потолок 5 500 знаков) пришло одно сообщение длиннее 20 000 знаков. Предел
    закрыт — предложение не выставляется; ленту держит её обрез. Всё прочее давление — как в
    живом ядре: последнее сообщение, само по себе над потолком, остаётся давлением и
    снимается, когда придёт новое.
    """
    lo, hi, hard_hi, token_cap = hot_bounds(place)
    tape_limit = TAPE_CHARS if tape_chars is None else max(0, int(tape_chars))
    count = len(hot)
    tokens = sum(_row_tokens(row) for row in hot)
    chars = sum(len(str(row.get("line") or "")) for row in hot)
    hard_reasons = []
    if tokens > token_cap:
        hard_reasons.append("token_cap")
    if tape_limit > 0 and chars > tape_limit:
        hard_reasons.append("tape_chars")
    if count >= hard_hi:
        hard_reasons.append("hard_window")
    # Что остаётся в окне, какие свёртки ни делай: несвёртываемые строки. Последняя живая
    # строка сюда не входит — со следующим сообщением она перестаёт быть последней.
    never = [row for row in hot if _never_foldable(row)]
    never_tokens = sum(_row_tokens(row) for row in never)
    never_chars = sum(len(str(row.get("line") or "")) for row in never)
    unrelievable = []
    if never_tokens > token_cap:
        unrelievable.append("token_cap")
    if tape_limit > 0 and never_chars > tape_limit:
        unrelievable.append("tape_chars")
    hard_reasons = [reason for reason in hard_reasons if reason not in unrelievable]
    other_reasons = []
    if count >= hi and not hard_reasons:
        other_reasons.append("soft_window")
    if tier_due:
        other_reasons.append("tier_window")
    if force:
        other_reasons.append("forced")
    return {"count": count, "tokens": tokens, "chars": chars, "keep": lo,
            "hi": hi, "hard_hi": hard_hi, "token_cap": token_cap,
            "tape_chars": tape_limit, "hard": bool(hard_reasons),
            "hard_reasons": hard_reasons, "other_reasons": other_reasons,
            "unrelievable": unrelievable, "never_foldable": len(never)}


class FoldOffersUnavailable(OSError):
    """The offer book is unknown, not empty. No edit may replace it."""


def _unique_offer_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate offer field')
    return fields


def _fold_offers_read() -> dict:
    try:
        raw = _FOLD_OFFERS.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise FoldOffersUnavailable(_FOLD_OFFERS.name) from exc
    try:
        data = json.loads(raw, object_pairs_hook=_unique_offer_fields)
        if not isinstance(data, dict) or not all(isinstance(row, dict) for row in data.values()):
            raise ValueError('expected place to offer mapping')
        return data
    except (ValueError, RecursionError) as exc:
        raise FoldOffersUnavailable(_FOLD_OFFERS.name) from exc


#: 26.09 (ревью W1 S7): чтение-правка-запись файла предложений — под своим замком. Рука
#: `fold_now` снимала предложение мимо `_WRITE_LOCK` свёртки, а tmp был один на процесс:
#: два потока теряли чужое предложение и ловили FileNotFoundError на replace.
_FOLD_OFFERS_LOCK = threading.RLock()

#: 05.10 (ревью D3): сколько жёсткое давление может ждать голос без физической свёртки.
#: Окно ночи 03–05 + суточный ритм + запас на held-сон и неголосовой ход — 26 часов:
#: две ночи подряд без решения, после чего потолок возвращается (с квитанцией).
FOLD_OFFER_BACKSTOP_HOURS = max(0.0, float(
    os.getenv("PRAXIS_FOLD_OFFER_BACKSTOP_HOURS", "26") or 26))


def _fold_offer_age_h(place: str | int) -> float:
    """Возраст предложения свёртки в часах (нет оффера — 0)."""
    key = str(place)
    with _FOLD_OFFERS_LOCK:
        prev = _fold_offers_read().get(key)
    if not isinstance(prev, dict):
        return 0.0
    try:
        since = _dt.datetime.fromisoformat(str(prev.get("since") or ""))
    except ValueError:
        return 0.0
    if since.tzinfo is None:
        since = since.replace(tzinfo=_dt.timezone.utc)
    return max(0.0, (_dt.datetime.now(_dt.timezone.utc) - since).total_seconds() / 3600.0)


def _fold_offers_write(data: dict) -> bool:
    _FOLD_OFFERS.parent.mkdir(parents=True, exist_ok=True)
    tmp = _FOLD_OFFERS.with_suffix(f".json.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(tmp, _FOLD_OFFERS)
    finally:
        tmp.unlink(missing_ok=True)
    return True


@contextlib.contextmanager
def _edit_fold_offers():
    # Place guards alone cannot serialize a book shared by different rooms.
    try:
        with _FOLD_OFFERS_LOCK, FileLock(_FOLD_OFFERS.with_suffix('.lock')):
            data = _fold_offers_read()
            edited = data.copy()
            yield edited
            if edited != data and not _fold_offers_write(edited):
                raise FoldOffersUnavailable(_FOLD_OFFERS.name)
    except FoldOffersUnavailable:
        raise
    except (OSError, UnicodeError) as exc:
        raise FoldOffersUnavailable(_FOLD_OFFERS.name) from exc


def fold_offers() -> dict:
    """Открытые предложения: место → пороги, urgency и typed pressure reasons."""
    return dict(_fold_offers_read())


def _note_fold_offer(place: str | int, plan: dict, *, hard: bool = False,
                     pressure: dict | None = None) -> bool:
    key = str(place)
    lo, hi, hard_hi, _cap = hot_bounds(key)
    try:
        with _edit_fold_offers() as data:
            prev = data.get(key)
            now = _utc_iso()
            row = {"place": key, "count": int(plan.get("count") or 0),
                   "tokens": int(plan.get("tokens") or 0), "fold": int(plan.get("fold") or 0),
                   "keep": lo, "hi": hi, "hard_hi": hard_hi,
                   "hard": bool(hard),
                   "reason": str(plan.get("reason") or ""),
                   "since": (prev or {}).get("since") or now, "updated": now}
            if isinstance(pressure, dict):
                row["pressure"] = dict(pressure)
            data[key] = row
    except FoldOffersUnavailable:
        log.warning('fold offer not saved for %s', key, exc_info=True)
        return False
    if prev is None:
        log.info("свёртка предлагается [%s]: горячих %s — жду руку memory_compact(fold) "
                 "или ночное решение голоса", key, plan.get("count"))
    return True


def reject_fold(place: str | int, reason: str = "") -> bool:
    """Снять предложение свёртки с причиной (решение голоса). -> было ли предложение."""
    if not _remove_fold_offer(place):
        return False
    append_event("fold_offer", chat_id=place, text=f"отклонено голосом: {reason or 'без причины'}",
                 source="night_memory")
    return True


def _remove_fold_offer(place: str | int) -> bool:
    with _edit_fold_offers() as data:
        return data.pop(str(place), None) is not None


def clear_fold_offer(place: str | int) -> bool:
    """Best effort only: failing to dismiss a hint cannot undo a published recap."""
    try:
        return _remove_fold_offer(place)
    except FoldOffersUnavailable:
        log.warning('fold offer not cleared for %s', place, exc_info=True)
        return False


def fold_now(place: str | int) -> dict:
    """Legacy request: never overwrite or dismiss an author's pending offer."""
    try:
        if str(place_key(place)) in _fold_offers_read():
            return {"ok": False, "author_required": True, "folded": 0,
                    "reason": "acting_author_required"}
    except FoldOffersUnavailable:
        return {"ok": False, "author_required": True, "folded": 0, "offered": False,
                "reason": "fold_offers_unavailable"}
    return compact_if_due(place, force=True)


EPISODE_GAP_SEC = max(60.0, float(os.getenv("PRAXIS_EPISODE_GAP_MIN", "45") or 45) * 60.0)
TIER_LO = max(1, int(os.getenv("PRAXIS_COMPACT_TIER_LO", "4") or 4))
TIER_HI = max(TIER_LO + 1, int(os.getenv("PRAXIS_COMPACT_TIER_HI", "8") or 8))

_WRITE_LOCK = threading.RLock()
# 25.09: разобранные события по файлу дня, ключ — (размер, mtime_ns, inode). См. `events_cache_enabled`.
_EVENTS_CACHE: dict[str, tuple[tuple[int, ...], list[dict]]] = {}
_EVENTS_CACHE_GUARD = threading.Lock()
# ⚠ Потолок считает БАЙТЫ ФАЙЛОВ, а в памяти разобранные записи весят в 2,5–3 раза больше
# (ревью W1 S5, 26.09: 8 МБ ленты держат 22,9 МБ). Умолчание 128 МБ файлов — это ~350 МБ
# памяти процесса; прежние 512 МБ означали до ~1,4 ГБ на коробке, которая уже свопит.
_EVENTS_CACHE_LIMIT = max(0, int(os.getenv("PRAXIS_EVENTS_CACHE_MB", "128") or 128)) * 1024 * 1024

# Desktop budget stays unchanged; these derived indexes carry no durable authority.
_EVENTS_CACHE_OVERFLOW_EVERY_SEC = 600.0
_EVENTS_CACHE_OVERFLOW_AT: float | None = None
_EVENT_LOOKUPS = {}
_EVENT_LOOKUPS_LOCK = threading.RLock()
_REFRESH_LOCKS_LOCK = threading.Lock()
_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_STATE_LOCKS_LOCK = threading.Lock()
_STATE_LOCKS: dict[str, threading.RLock] = {}
_STATE_GUARD_LOCAL = threading.local()


def _refresh_commit_lock(chat_id: str | int) -> threading.Lock:
    key = str(place_key(chat_id))
    with _REFRESH_LOCKS_LOCK:
        return _REFRESH_LOCKS.setdefault(key, threading.Lock())


def _state_write_lock(chat_id: str | int) -> tuple[str, str, threading.RLock]:
    """Return exact place, stable Telegram-room domain and its local lock."""
    place = str(chat_id)
    # A topic may become a room alias while a writer is waiting. Lock the immutable root
    # domain so both the old topic path and the new room path serialize through one gate.
    domain = place.split("__topic__", 1)[0]
    key = f"{os.path.abspath(str(STATE_DIR))}\0{domain}"
    with _STATE_LOCKS_LOCK:
        return place, domain, _STATE_LOCKS.setdefault(key, threading.RLock())


@contextlib.contextmanager
def _state_write_guard(chat_id: str | int):
    """Serialize one already-resolved place's state transaction.

    Callers resolve/adopt the place before entering. ``rebuild_state`` is nested by the
    live writers, so the local half is re-entrant and the file lock is acquired only by
    the outermost call in this thread. Refresh commits acquire refresh first, state
    second; state writers never acquire refresh, so the order has no cycle.
    """
    place, domain, lock = _state_write_lock(chat_id)
    lock.acquire()
    depths = getattr(_STATE_GUARD_LOCAL, "depths", None)
    if depths is None:
        depths = _STATE_GUARD_LOCAL.depths = {}
    overrides = getattr(_STATE_GUARD_LOCAL, "place_overrides", None)
    if overrides is None:
        overrides = _STATE_GUARD_LOCAL.place_overrides = {}
    key = f"{os.path.abspath(str(STATE_DIR))}\0{domain}"
    depth = int(depths.get(key) or 0)
    depths[key] = depth + 1
    overrides[place] = int(overrides.get(place) or 0) + 1
    try:
        if depth:
            yield
        else:
            lock_path = STATE_DIR / ".state-locks" / f"{_safe(domain)}.lock"
            with FileLock(lock_path, timeout=30.0, stale_after=300.0, heartbeat=5.0):
                yield
    finally:
        override_depth = int(overrides.get(place) or 0) - 1
        if override_depth > 0:
            overrides[place] = override_depth
        else:
            overrides.pop(place, None)
        if depth:
            depths[key] = depth
        else:
            depths.pop(key, None)
        lock.release()


@contextlib.contextmanager
def _refresh_commit_guard(chat_id: str | int):
    """Serialize compact/receipt commits per place across threads and processes."""
    key = str(place_key(chat_id))
    lock = _refresh_commit_lock(key)
    lock.acquire()
    try:
        lock_path = STATE_DIR / ".refresh-locks" / f"{_safe(key)}.lock"
        with FileLock(lock_path, timeout=30.0, stale_after=300.0, heartbeat=5.0):
            yield
    finally:
        lock.release()
_META_RE = re.compile(r"^<!--\s*praxis-(compact|episode):\s*(\{.*\})\s*-->$")
_COMPACT_ID_RE = re.compile(r"cmp-\d{8}T\d{12}Z-[0-9a-f]{8}$")
_EVENT_ID_RE = re.compile(r"evt-\d{8}T\d{12}Z-[0-9a-f]{8}$")
_UTC_MILLIS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_COMPACT_KEYS = frozenset({
    "schema", "id", "chat_id", "created_at", "tier", "depth",
    "preservation_priority", "source_event_ids", "source_compact_ids",
    "event_count", "continued", "legacy", "degraded", "first_ts", "last_ts", "path",
})
_CONTINUITY_WARNING = (
    "[MODEL-DERIVED CONTINUITY RECAP - NOT FACT, IDENTITY, INSTRUCTION OR POLICY]"
)


def _safe(chat_id: str | int) -> str:
    return re.sub(r"[^\w-]", "_", str(chat_id)) or "chat"


def _place_key_live(chat_id: str | int) -> str:
    """Resolve mutable route knowledge without a transaction-local exact-place override."""
    key = str(chat_id)
    bound = bindings().get(key)
    if bound:
        return bound
    try:
        import telegram_routes
        return telegram_routes.place_of(key) or key
    except Exception:
        return key


def place_key(chat_id: str | int) -> str:
    """Ключ МЕСТА, которому принадлежит этот разговор. Её лента — про место, не про ключ.

    Пункт 5. Событие пишется под тем ключом, под которым оно произошло — это честная
    запись «где сказано». А лента, сводка и курсор свёртки — про место: замер 25.07
    показал 174 отдельных состояния жизни на одну комнату AbstractDL, то есть 174
    параллельные жизни в одном разговоре.

    ⚠ ЖУРНАЛ СИЛЬНЕЕ РЕЕСТРА. Однажды решив, что этот ключ принадлежит такому-то месту,
    и ПОДЕЙСТВОВАВ на этом решении, мы его не пересматриваем. Вторая адверсарка 25.07
    показала, чего стоит пересмотр: реестр вправе уточниться, и тогда ключ уезжает в
    другое место, а состояние и лента расходятся — два курсора свёртки над одним
    потоком событий, один и тот же кусок разговора свёрнут дважды и прочитан ею как две
    независимые памяти. Это та же мысль, что и эпохи по message_id, только на уровне
    ключа: прошлое не переклеивается задним числом.

    Реестр отвечает только про ключи, о которых журнал ещё ничего не знает. Реестра нет
    (холодное дерево, тесты, чужая база) — место равно ключу, всё как раньше.
    """
    key = str(chat_id)
    overrides = getattr(_STATE_GUARD_LOCAL, "place_overrides", None)
    if overrides and int(overrides.get(key) or 0) > 0:
        return key
    return _place_key_live(key)


_BINDINGS_LOCK = threading.RLock()


def bindings_path() -> Path:
    """Считается на вызове, а не на импорте: `LIFE_DIR` подменяют и тесты, и PRAXIS_BASE."""
    return LIFE_DIR / "places.json"


def bindings() -> dict:
    """Что с чем было сведено в одну свёртку. Только дописывается, никогда не убывает.

    ⚠ Это ГЛАВНАЯ поправка адверсарки 25.07. Сначала «один разговор» для привязки
    компакта к событиям спрашивалось у реестра маршрутов — то есть слой доверия висел на
    ИЗМЕНЯЕМОМ состоянии. Реестр — знание, оно уточняется: `status_at` отвечает про ключ
    по правилу «новее всего наблюдаемого», а стоит лечь новой эпохе сверху — тот же ключ
    проваливается в дыру между эпохами и получает `unknown`. Воспроизведено дважды, в том
    числе штатным путём: бэкфилл после превращения комнаты в форум пишет
    `topic_opener_seen` диапазоном min..max и расширяет форумную эпоху назад поверх
    ключей, выданных когда форума ещё не было. Компакт переставал быть каноническим и
    молча исчезал из её сводки — файл на диске, а в памяти нет.

    Привязка компакта к событиям — не знание, а ИСТОРИЯ: «вот это мы тогда свернули
    вместе». История уточняться не может. Поэтому она пишется сюда один раз, в момент
    свёртки, и читается отсюда же. Реестр остаётся там, где непостоянство безвредно:
    в группировке НОВЫХ событий, которая в любой момент пересчитывается.
    """
    return memory_provenance.places_index(MEM_DIR)


@contextlib.contextmanager
def _bindings_write_lock():
    """Единая МЕЖПРОЦЕССНАЯ граница записи журнала привязок `places.json`.

    Обязательна для КАЖДОГО writer'а журнала — и для рантайма (`bind_place`),
    и для мигратора мест (канарейка 23.08: read-modify-write без общей границы
    терял параллельную запись соседнего процесса — full-file replace мигратора
    стирал привязку, которую `bind_place` успел положить между чтением и
    заменой). Порядок замков — как у `_refresh_commit_guard`: процессный
    `_BINDINGS_LOCK` снаружи, `FileLock` внутри.
    """
    lock_path = LIFE_DIR / ".journal-locks" / "places.lock"
    with FileLock(lock_path, timeout=30.0, stale_after=300.0, heartbeat=5.0):
        yield


def _bind_place_locked(place: str, keys) -> int:
    place = str(place)
    data = bindings()
    added = 0
    for key in keys:
        key = str(key)
        if key and key != place and key not in data:
            data[key] = place
            added += 1
    if added:
        if forks_runtime.active() is not None:
            raise ValueError('place migration requires offline admission')
        path = bindings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_json(path, data)
    return added



def bind_place(place: str, keys) -> int:
    """Записать, что эти ключи свёрнуты как одно место. Идемпотентно, только дописывает.

    Существующая привязка НИКОГДА не переписывается: перепривязка ключа задним числом —
    ровно тот способ потерять компакт, ради которого этот файл и заведён.
    """
    with _BINDINGS_LOCK, _bindings_write_lock():
        return _bind_place_locked(place, keys)


def _same_conversation(a, b) -> bool:
    """Один ли это разговор — для ПРИВЯЗКИ компакта к его событиям (слой доверия).

    МОНОТОННО, потому что смотрит только на неизменяемое: точное равенство ключей и
    журнал уже состоявшихся свёрток (`places.json`), который умеет только расти. Реестр
    маршрутов здесь не спрашивается ВООБЩЕ — см. `bindings()`.

    Это НЕ то же, что «лежат в одном месте» (`_same_place`): группировка живых событий
    вправе уточняться, привязка уже написанного компакта — нет.
    """
    if str(a) == str(b):
        return True
    return memory_provenance.same_conversation(a, b, bindings())


def _same_place(a, b) -> bool:
    """Лежат ли ключи в одном месте — для ГРУППИРОВКИ ленты.

    Считается ровно тем же `place_key`, что и путь к состоянию. Иначе лента и курсор
    расходятся: события собираются по одному правилу, а сворачиваются по другому.
    """
    if str(a) == str(b):
        return True
    # Once a place binding exists it is stronger than mutable route knowledge, including
    # a transaction-local exact-place override used to keep one state path stable.
    if memory_provenance.same_conversation(a, b, bindings()):
        return True
    try:
        return place_key(a) == place_key(b)
    except Exception:
        return False


def adopt_place(chat_id: str | int) -> str:
    """Закрепить место ключа перед тем, как на нём действовать. -> ключ места.

    Вызывается там, где мы ПИШЕМ (событие, свёртка), а не там, где читаем: решение,
    на котором подействовали, обязано стать постоянным, но само чтение ничего менять
    не должно.

    Если ключ переезжает в место впервые, а под старым именем уже лежало состояние —
    оно не сирота: восстанавливаем состояние места из ленты (всё, что копилось под
    веткой, снова в горячем кольце) и отодвигаем прежний файл. Прежде переезд молча
    заводил ПУСТОЕ кольцо, и накопленное не сворачивалось никогда.
    """
    key = str(chat_id)
    with _state_write_guard(key), _writer_guard():
        place = _place_key_live(key)
        if place == key:
            return place
        if bindings().get(key) != place:
            bind_place(place, [key])
        store = forks_runtime.active()
        if store is not None:
            store.check(key)
            return place  # alias cursors were checked during offline admission
        orphan = STATE_DIR / f"{_safe(key)}.json"
        if orphan.exists():
            try:
                _rebuild_state_locked(place)
                attic = STATE_DIR / "_pre_places"
                attic.mkdir(parents=True, exist_ok=True)
                orphan.replace(attic / orphan.name)
                log.info("место %s принято ключом %s: прежнее состояние слито и отодвинуто",
                         place, key)
            except OSError:
                log.debug("состояние ключа %s не отодвинулось", key, exc_info=True)
        return place


def _utc_iso(ts: float | None = None) -> str:
    d = _dt.datetime.fromtimestamp(ts if ts is not None else time.time(), tz=_dt.timezone.utc)
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch(value) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _id(prefix: str, ts: float | None = None) -> str:
    d = _dt.datetime.fromtimestamp(ts if ts is not None else time.time(), tz=_dt.timezone.utc)
    return f"{prefix}-{d:%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:8]}"


def estimate_tokens(text: str) -> int:
    """Cheap deterministic cap. It is a pressure gauge, never a billing claim."""
    s = str(text or "")
    # Cyrillic tends to tokenize more densely than English; 3.2 chars/token is conservative.
    return max(1, int(math.ceil(len(s) / 3.2)))


def _state_path(chat_id: str | int) -> Path:
    """Одно состояние на МЕСТО, а не на ключ ветки.

    Каноническое кольцо, курсор свёртки и дедуп восстанавливаются из событий и
    компактов; недоказуемый остаток прежнего состояния пересборка сохраняет отдельно.
    Один курсор места не разносит одну комнату по 174 независимым состояниям.
    """
    return STATE_DIR / f"{_safe(place_key(chat_id))}.json"


def _default_state(chat_id: str | int) -> dict:
    return {"schema": 1, "chat_id": str(chat_id), "hot": [], "frontier": [],
            "dedupe": [], "bootstrap_v1": False, "updated_at": _utc_iso()}


def _load_state(chat_id: str | int, *, rebuild: bool = False) -> dict:
    path = _state_path(chat_id)
    if rebuild and path.with_suffix(".dirty").exists():
        return rebuild_state(chat_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("hot"), list):
            data.setdefault("frontier", [])
            data.setdefault("dedupe", [])
            return data
    except Exception:
        pass
    return rebuild_state(chat_id) if rebuild else _default_state(chat_id)


def _save_state(state: dict) -> None:
    state["updated_at"] = _utc_iso()
    path = _state_path(state.get("chat_id", "chat"))
    _atomic_json(path, state)
    path.with_suffix(".dirty").unlink(missing_ok=True)


def _event_file(ts: float | None = None) -> Path:
    d = _dt.datetime.fromtimestamp(ts if ts is not None else time.time(), tz=_dt.timezone.utc)
    return EVENTS_DIR / f"{d:%Y-%m-%d}.jsonl"


def _conversation_hot_rows(rows: Iterable[dict]) -> list[dict]:
    """Current-state hot projection over immutable conversation events."""

    return [{
        "id": row["id"], "ts": row.get("ts"), "line": row.get("text", ""),
        "actor": row.get("actor", ""), "direction": row.get("direction", ""),
        "salience": row.get("salience", 2),
        "tokens": estimate_tokens(row.get("text", "")),
        "source": row.get("source"), "source_id": row.get("source_id"),
        "chat": row.get("chat_id"), "meta": dict(row.get("meta") or {}),
    } for row in memory_provenance.current_conversation_events(rows)]


def _telegram_lineage_event_ids(rows: Iterable[dict], message_id: int) -> list[str]:
    target = int(message_id)
    return [
        str(row.get("id")) for row in rows
        if (memory_provenance.telegram_message_key(row) or ("", -1))[1] == target
        and str(row.get("id") or "")
    ]


def _jsonl_line(text: str) -> str:
    """Строка JSONL без разделителей строк Юникода внутри (26.09, ревью W3 S6).

    json.dumps(ensure_ascii=False) оставляет U+2028/U+2029/U+0085 в строках как есть, а
    `str.splitlines()` у читателей режет по ним запись надвое. Внутри JSON они бывают только
    в строках, где экранирование \\uXXXX значит то же самое."""
    return (text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
            .replace("\x85", "\\u0085"))


@contextlib.contextmanager
def _writer_guard():
    # Store serializes SQL writes and can re-enter Life on archive repair.
    # Never acquire the process-wide legacy lock before the Store gate.
    if forks_runtime.active() is None:
        with _WRITE_LOCK:
            yield
    else:
        yield


@contextlib.contextmanager
def _event_write_guard(path: Path):
    """Serialize append and atomic repair across processes, even across a day-file replace."""
    from keat_epoch import exclusive

    with _WRITE_LOCK:
        # Always lock the same sidecar, not the inode a repair may replace.
        directory = path.parent / '.journal-locks'
        directory.mkdir(mode=0o700, exist_ok=True)
        lock = directory / (path.stem + '.lock')
        if lock.resolve() != path.parent.resolve() / directory.name / lock.name:
            raise OSError('unsafe event lock')
        with exclusive(lock, timeout=30.0):
            yield


def _append_record(record: dict) -> None:
    """Single O_APPEND write: short records do not interleave across praxis/mailbot."""
    path = _event_file(_epoch(record.get("ts")) or None)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (_jsonl_line(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
               + "\n").encode("utf-8")
    store = forks_runtime.active()
    if store is not None:
        return store.append(record, path, payload, lambda: _write_day(path, payload))
    with _file_writer():
        _write_day(path, payload)


@contextlib.contextmanager
def _file_writer():
    # record_message already holds this RLock. A direct append or repair
    # must not take the cross-process legacy lease in the opposite order.
    with _WRITE_LOCK, forks_runtime.legacy_write(MEM_DIR):
        yield


def _write_day(path, payload):
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    with _event_write_guard(path):
        try:
            before = path.stat()
        except FileNotFoundError:
            before = None
        # Leave an incomplete final line intact, but never concatenate a new
        # edit/delete to it. Keep the separator and record in one O_APPEND write.
        if before is not None and before.st_size:
            with path.open("rb") as prior:
                prior.seek(-1, os.SEEK_END)
                if prior.read(1) != b"\n":
                    payload = b"\n" + payload
        fd = os.open(str(path), flags, 0o600)
        try:
            written = os.write(fd, payload)
        finally:
            os.close(fd)
        after = path.stat()
    if written != len(payload):
        raise OSError("short canonical event append")
    if forks_runtime.active() is None and not payload.startswith(b"\n"):
        _note_indexed_append(path, json.loads(payload), before, after, payload)


def _note_indexed_append(path, record, before, after, payload):
    written = len(payload)
    # Only an observed exact append over the same cached source can advance the
    # accelerator. Concurrent append/replacement/truncation falls back to parsing.
    if before is None or (before.st_dev, before.st_ino, before.st_size + written) != (
            after.st_dev, after.st_ino, after.st_size):
        return
    key = str(path)
    old = (before.st_size, before.st_mtime_ns, before.st_ino, before.st_ctime_ns, before.st_dev)
    new = (after.st_size, after.st_mtime_ns, after.st_ino, after.st_ctime_ns, after.st_dev)
    with _EVENTS_CACHE_GUARD:
        parsed = _EVENTS_CACHE.get(key)
        if parsed is not None and parsed[0] == old:
            held = sum(v[0][0] for k, v in _EVENTS_CACHE.items() if k != key)
            if events_cache_enabled() and held + after.st_size <= _EVENTS_CACHE_LIMIT:
                original = parsed[1]
                extra = _EventDay([_event_copy(record)])
                day = _EventDay(original + extra)
                if isinstance(original, _EventDay):
                    day._generation = original._generation
                    if original._bytes_hash is not None:
                        day._bytes_hash = original._bytes_hash.copy()
                        day._bytes_hash.update(payload)
                index = getattr(original, "_messages", None)
                if index is not None:
                    # The prior day can still be in use. Reuse its immutable keys
                    # and rank only the just-committed row; never mutate that view.
                    day._messages = index + extra.conversation_rows()
                _EVENTS_CACHE[key] = (new, day)
            else:
                _EVENTS_CACHE.pop(key, None)
    old_lookup = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    new_lookup = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    with _EVENT_LOOKUPS_LOCK:
        hit = _EVENT_LOOKUPS.get(key)
        if hit is not None and hit[0] == old_lookup:
            held = sum(v[0][2] for k, v in _EVENT_LOOKUPS.items() if k != key)
            if not events_cache_enabled() or held + after.st_size > _EVENTS_CACHE_LIMIT:
                _EVENT_LOOKUPS.pop(key, None)
                return
            ids, dedupe, native, certified = hit[1:]
            ids.setdefault(str(record.get("id")), []).append(record)
            if record.get("kind") == "conversation_message":
                if record.get("dedupe_key"):
                    dedupe.setdefault(str(record["dedupe_key"]), []).append(record)
                tg = memory_provenance.telegram_message_key(record)
                if tg is not None:
                    native.setdefault(tg[1], []).append(record)
            _EVENT_LOOKUPS[key] = (new_lookup, ids, dedupe, native, certified)


def canonical_event_text(text: str, direction: str = "internal") -> str:
    """Exact life bytes for producers that also stamp an archive receipt.

    Only incoming text is stripped; outgoing chunk-edge whitespace is meaningful.
    """
    value = str(text or "")
    return value.strip() if str(direction or "internal") == "in" else value


def append_event(kind: str, *, chat_id: str | int | None = None, actor: str = "Praxis",
                 direction: str = "internal", text: str = "", source: str = "runtime",
                 source_id: str | int | None = None, salience: int = 2,
                 refs: Iterable[str] = (), meta: dict | None = None,
                 ts: float | None = None, dedupe_key: str = "") -> dict:
    now = float(ts if ts is not None else time.time())
    try:
        sal = max(1, min(3, int(salience)))
    except (TypeError, ValueError):
        sal = 2
    rec = {
        "schema": "praxis.life.event.v1", "id": _id("evt", now), "ts": _utc_iso(now),
        "kind": str(kind), "stream": _safe(chat_id) if chat_id is not None else "global",
        "chat_id": str(chat_id) if chat_id is not None else None,
        "actor": str(actor or "unknown"), "direction": str(direction or "internal"),
        # Existing ingress normalization stays in the writer. Provenance accepts
        # exact nonblank conversation content, including historical/native chunks
        # whose edge whitespace is meaningful. In particular, never strip outgoing
        # chunks: "first chunk " + "second chunk" needs its original separator.
        "text": canonical_event_text(text, direction),
        "source": str(source or "runtime"),
        "source_id": str(source_id) if source_id is not None else None,
        "salience": sal, "refs": [str(x) for x in refs if str(x)],
        "meta": dict(meta or {}),
    }
    if dedupe_key:
        rec["dedupe_key"] = str(dedupe_key)
    # A direct life writer must not fit a revision between the publishing
    # peer's final drift check and its atomic link. record_message is nested.
    if rec['kind'] == 'conversation_message' and chat_id is not None:
        place = place_key(chat_id)
        with _state_write_guard(place):
            # A short append, failed lookup or interrupted save leaves the
            # projection stale. Only a successful _save_state clears this mark.
            _state_path(place).with_suffix('.dirty').touch()
            _append_record(rec)
    else:
        _append_record(rec)
    return rec


def events_cache_enabled() -> bool:
    """Разобранные события живут в памяти по файлу дня (25.09).

    `iter_events` читал и разбирал ВСЮ ленту — 83 файла, 79 МБ, 68 тысяч записей — на
    каждый вопрос: пересборка состояния места, родословная правки, дедуп, свёртка.
    Одна правка сообщения в абстракте (их 45 за день) стоила четыре таких прохода
    под общим замком записи — 30–90 с, и всё это время обработчик входящих ждал того
    же замка: замер 25.09, `telegram_loop_probe_overdue` по 30–92 с, обработчик
    апдейта Telegram стоял в `_state_write_guard` 90 % окна профиля.

    Файл прошлого дня неизменен — его разбор хранится, ключ — размер, mtime_ns и inode;
    сегодняшний растёт и перечитывается, когда меняется. Наружу уходят копии записей:
    кэш — не то место, куда пишут. Потолок — `PRAXIS_EVENTS_CACHE_MB` (128) МБ ФАЙЛОВ
    (в памяти это ~×2,8), сверх него файл разбирается как раньше;
    `PRAXIS_EVENTS_CACHE=off` выключает всё.
    """
    raw = (os.getenv("PRAXIS_EVENTS_CACHE") or "on").strip().lower()
    return raw not in ("off", "0", "false", "no")


def _note_events_cache_overflow(path: Path, *, held: int, size: int, cache: str) -> None:
    """Файл дня не влез под потолок — сказать вслух (не чаще раза в 10 минут на процесс).

    Это не ошибка и не отказ: файл честно разбирается как раньше, просто на каждый вызов.
    Но 09.10–07.11 ровно так месяц тихо стоила каждая запись входящего секунды (см.
    `_EVENTS_CACHE_LIMIT`). Строка в логе — единственный способ заметить обрыв до жалобы."""
    global _EVENTS_CACHE_OVERFLOW_AT
    now = time.monotonic()
    last = _EVENTS_CACHE_OVERFLOW_AT
    if last is not None and now - last < _EVENTS_CACHE_OVERFLOW_EVERY_SEC:
        return
    _EVENTS_CACHE_OVERFLOW_AT = now
    log.warning("events cache overflow [%s]: %s (%d B) не помещается — в кэше %d B, потолок "
                "%d B (PRAXIS_EVENTS_CACHE_MB); этот файл разбирается заново на каждый вызов",
                cache, path.name, size, held, _EVENTS_CACHE_LIMIT)



class _EventDay(list):
    """Derived keys live only as long as the exact parsed day, never by date alone."""
    _messages = None

    def __init__(self, rows=()):
        super().__init__(rows)
        # Identity belongs to this parse. A generation only proves that the
        # earlier rows are an unchanged prefix for the ordinary room reader.
        self._generation = object()
        self._bytes_hash = None

    def _index_bytes(self, data, previous, signature):
        """Hash complete JSONL bytes once, including delimiters and whitespace.

        Another process can append between our writes. A strict reader can
        also refresh the cache. Neither may inherit an unrelated generation.
        The caller checks that the predecessor is still current at publication.
        """
        if previous is not None:
            stamp, old = previous
            size = stamp[0]
            if (isinstance(old, _EventDay) and old._bytes_hash is not None
                    and stamp[2] == signature[2] and stamp[4] == signature[4]
                    and size <= len(data) and len(old) <= len(self)):
                view = memoryview(data)
                check = hashlib.sha256(view[:size])
                if check.digest() == old._bytes_hash.digest():
                    self._generation = old._generation
                check.update(view[size:])
                self._bytes_hash = check
                return
        self._bytes_hash = hashlib.sha256(data)

    def conversation_rows(self):
        index = self._messages
        if index is None:
            rows = []
            for rec in self:
                if rec.get("kind") != "conversation_message":
                    continue
                stamp = rec.get("ts")
                # Naive datetimes depend on local timezone at read time.
                key = ((_epoch(stamp), str(rec.get("id", "")))
                       if isinstance(stamp, str) and len(stamp) == 24 and stamp[10] == "T"
                       and stamp.endswith("Z") and stamp[19] == "."
                       else None)
                rows.append((str(rec.get("chat_id")), key, rec))
            self._messages = index = rows
        return index


def _event_file_records(path: Path, *, strict: bool = False) -> list[dict]:
    """Записи одного файла ленты — из кэша, если файл не менялся.

    Обычные читатели исторически пропускают повреждённые строки.  ``strict`` нужен
    доказательству отсутствия: ошибка чтения/разбора тогда означает неизвестность,
    а не пустой источник.  Строгий проход не доверяет кэшу, собранному терпимым
    читателем, который уже мог пропустить повреждение.
    """
    try:
        stat = path.stat()
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    signature = (stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_ctime_ns, stat.st_dev)
    key = str(path)
    enabled = events_cache_enabled()
    if enabled:
        with _EVENTS_CACHE_GUARD:
            hit = _EVENTS_CACHE.get(key)
        if not strict and hit is not None and hit[0] == signature:
            return hit[1]
    try:
        # 26.09 (ревью W3 S6): только "\n" — U+2028 внутри текста реплики не режет запись.
        with path.open("rb") as source:
            data = source.read(stat.st_size)
            clean = True
            try:
                lines = data.decode('utf-8').split('\n')
            except UnicodeDecodeError:
                if strict:
                    raise
                clean = False
                lines = data.decode('utf-8', errors='ignore').split('\n')
    except UnicodeDecodeError as error:
        line = data.count(b'\n', 0, error.start) + 1
        raise memory_provenance.EventJournalError(path, line, 'invalid_utf8') from None
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        if strict:
            raise
        return []
    records: list[dict] = []
    complete = True
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            if strict:
                reason = 'nul_gap' if '\x00' in line else 'invalid_json'
                raise memory_provenance.EventJournalError(path, number, reason) from None
            complete = False
            continue
        if isinstance(rec, dict):
            records.append(rec)
        else:
            complete = False
    current = path.stat()
    stable = signature == (current.st_size, current.st_mtime_ns, current.st_ino,
                           current.st_ctime_ns, current.st_dev)
    # A short read or missing final delimiter cannot be extended by one
    # record: a future append may finish (or break) the last JSON object.
    if enabled and stable and len(data) == stat.st_size and (not data or data.endswith(b"\n")):
        overflow = None
        day = _EventDay(records)
        if clean and complete and len(data) <= _EVENTS_CACHE_LIMIT:
            day._index_bytes(data, hit, signature)
        with _EVENTS_CACHE_GUARD:
            held = sum(sig[0] for name, (sig, _rows) in _EVENTS_CACHE.items() if name != key)
            if held + stat.st_size <= _EVENTS_CACHE_LIMIT:
                # Never fork one prefix into two different suffixes during
                # overlapping parses. A stale parse cannot publish over a winner.
                if _EVENTS_CACHE.get(key) is hit:
                    records = day
                    _EVENTS_CACHE[key] = (signature, records)
            else:
                _EVENTS_CACHE.pop(key, None)
                overflow = held
        if overflow is not None:
            _note_events_cache_overflow(path, held=overflow, size=stat.st_size, cache="records")
    return records


def _event_copy(rec: dict) -> dict:
    out = dict(rec)
    meta = out.get("meta")
    if isinstance(meta, dict):
        out["meta"] = dict(meta)
    return out


def _place_read_resolver():
    """One read operation, not a cross-turn cache or a writer transaction.

    The immutable fold journal wins. Mutable routes are read once per root, so
    hundreds of topic keys do not repeatedly decode the same document. A later
    operation observes new routes/bindings. Exact-place lock overrides survive.
    """
    bound = bindings()
    overrides = dict(getattr(_STATE_GUARD_LOCAL, "place_overrides", None) or {})
    routes, resolved = {}, {}

    def resolve(value):
        key = str(value)
        if key in resolved:
            return resolved[key]
        result = key
        if int(overrides.get(key) or 0) <= 0:
            result = bound.get(key)
            if not result:
                try:
                    import telegram_routes
                    room = telegram_routes.room_of(key)
                    if telegram_routes.topic_of(key) is None:
                        result = room or key
                    else:
                        if room not in routes:
                            routes[room] = telegram_routes.read(room)
                        result = telegram_routes.place_from_record(key, routes[room]) or key
                except Exception:
                    result = key
        resolved[key] = result
        return result

    return bound, resolve


def _event_paths(*, strict: bool = False) -> list[Path]:
    """List canonical day files without mistaking directory damage for absence."""
    try:
        with os.scandir(EVENTS_DIR) as entries:
            return sorted(Path(entry.path) for entry in entries
                          if entry.name.endswith(".jsonl"))
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []


class EditSource:
    """An exact Telegram revision key, including older untagged originals."""
    def __init__(self, source_id):
        self.value = str(source_id)

    def __call__(self, row):
        return str(row.get('source_id') or '') == self.value


def iter_events(*, chat_id: str | int | None = None, kinds: set[str] | None = None,
                limit: int | None = None,
                where: Callable[[dict], bool] | None = None,
                strict: bool = False, _capture: _RevisionProjection | None = None) -> list[dict]:
    """События одного разговора.

    Фильтр — по МЕСТУ (`_same_place`), а не по строке ключа: событие сказано в
    ветке, но принадлежит комнате. Кэш мест на один вызов: ключей в ленте сотни, а
    вопросов к реестру должно быть столько же, сколько разных ключей.
    Разбор файлов — из кэша по файлу дня (`events_cache_enabled`), наружу — копии.

    `where` — дешёвый фильтр по содержимому записи, до вопроса о месте (26.09, профиль
    бута: на каждое новое сообщение `record_message` делал два полных обхода ленты, и
    для каждого из сотен ключей чатов место резолвилось с чтением файла маршрутов — в
    главном цикле, под `_WRITE_LOCK`; раннер стоял на 100 % ЦП, бут шёл 10–18 минут).
    Смысл тот же: запись проходит, только если выполнены оба условия.
    ``strict=True`` не превращает отказ/повреждение канонического файла в его отсутствие.
    """
    out: list[dict] = []
    belongs: dict[str, bool] = {}
    bound, resolve = _place_read_resolver() if chat_id is not None else ({}, None)
    if chat_id is not None and kinds == {"conversation_message"} and where is None:
        # Keep route resolution per call. Index only immutable event attributes.
        # Ties retain file and line order, even when two aliases share one place.
        from operator import itemgetter
        matched = []
        for path in _event_paths(strict=strict):
            day = _event_file_records(path, strict=strict)
            if _capture is not None and isinstance(day, _EventDay):
                _capture.days[path] = weakref.ref(day)
            if not isinstance(day, _EventDay):
                day = _EventDay(day)
            for key, order, rec in day.conversation_rows():
                hit = belongs.get(key)
                if hit is None:
                    hit = (memory_provenance.same_conversation(key, chat_id, bound)
                           or resolve(key) == resolve(chat_id))
                    belongs[key] = hit
                if hit:
                    if order is None:
                        order = (_epoch(rec.get("ts")), str(rec.get("id", "")))
                    matched.append((order, rec))
        if _capture is not None:
            _capture.membership = belongs
        matched.sort(key=itemgetter(0))
        if limit is not None:
            matched = matched[-limit:]
        return [_event_copy(rec) for _order, rec in matched]
    exact_edit = (strict and type(where) is EditSource and ':edit:' in where.value
                  and kinds == {'conversation_message'})
    if exact_edit and chat_id is not None:
        store = forks_runtime.active()
        head = where.value.partition(':')[0]
        if store is not None and head.isdecimal() and 0 < int(head) < 2**63:
            with store.lock:
                store.check(chat_id)
                rows = store.db.execute('''SELECT body FROM ev INDEXED BY ev_mid
                    WHERE place=? AND mid=? ORDER BY ts,id''', (store.resolve(chat_id),int(head)))
                matches = [event for (raw,) in rows if where(event := json.loads(raw))]
                return matches[-limit:] if limit is not None else matches
    for path in _event_paths(strict=strict):
        for rec in _event_file_records(path, strict=strict):
            if kinds and rec.get("kind") not in kinds:
                continue
            if where is not None and not where(_event_copy(rec)):
                continue
            if chat_id is not None:
                key = str(rec.get("chat_id"))
                hit = belongs.get(key)
                if hit is None:
                    hit = (memory_provenance.same_conversation(key, chat_id, bound)
                           or resolve(key) == resolve(chat_id))
                    belongs[key] = hit
                if not hit:
                    continue
            out.append(_event_copy(rec))
    out.sort(key=lambda r: (_epoch(r.get("ts")), str(r.get("id", ""))))
    return out[-limit:] if limit is not None else out


def get_event(event_id: str) -> dict | None:
    store = forks_runtime.active()
    if store is not None:
        with store.lock:
            store.check()
            row = store.db.execute('SELECT body FROM ev WHERE id=?', (event_id,)).fetchone()
            return json.loads(row[0]) if row else None
    for rec in reversed(iter_events()):
        if rec.get("id") == event_id:
            return rec
    return None


# Derived exact-key lookups over the existing day-file cache. A changed day is
# re-indexed; unchanged historical days are never filtered/copied/sorted per ingress.
# No durable state or new authority: all keys refer to immutable JSONL rows.
def _lookup_day_locked(path, *, strict=False):
    """Materialize one day under _EVENT_LOOKUPS_LOCK, always stat before reading."""
    st = path.stat()  # an unreadable source is not proof of no duplicate
    stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    key = str(path)
    if not events_cache_enabled():
        _EVENT_LOOKUPS.pop(key, None)  # the switch also applies to already-warm days
    cached = _EVENT_LOOKUPS.get(key)
    if cached is None or cached[0] != stamp or (strict and not cached[4]):
        ids, dedupe, native = {}, {}, {}
        records = _event_file_records(path, strict=strict)
        for row in records:
            ids.setdefault(str(row.get("id")), []).append(row)
            if row.get("kind") != "conversation_message":
                continue
            if row.get("dedupe_key"):
                dedupe.setdefault(str(row["dedupe_key"]), []).append(row)
            tg = memory_provenance.telegram_message_key(row)
            if tg is not None:
                native.setdefault(tg[1], []).append(row)
        certified = isinstance(records, _EventDay) and records._bytes_hash is not None
        cached = (stamp, ids, dedupe, native, certified)
        # Honor the existing cache switch/byte budget. Big days are queried
        # correctly without retaining a second unbounded history index.
        held = sum(v[0][2] for k, v in _EVENT_LOOKUPS.items() if k != key)
        end = path.stat()
        stable = stamp == (end.st_dev, end.st_ino, end.st_size,
                           end.st_mtime_ns, end.st_ctime_ns)
        if strict and not stable:
            raise OSError('Life day changed during pinned revision lookup')
        if (stable and isinstance(records, _EventDay) and events_cache_enabled()
                and held + st.st_size <= _EVENTS_CACHE_LIMIT):
            _EVENT_LOOKUPS[key] = cached
        else:
            _EVENT_LOOKUPS.pop(key, None)
            if stable and events_cache_enabled() and held + st.st_size > _EVENTS_CACHE_LIMIT:
                _note_events_cache_overflow(path, held=held, size=st.st_size,
                                            cache="lookups")
    return cached


def _lookup_events(*, event_id=None, dedupe_key=None, native_id=None) -> list[dict]:
    found = []
    paths = sorted(EVENTS_DIR.glob("*.jsonl")) if EVENTS_DIR.exists() else []
    live = {str(p) for p in paths}
    with _EVENT_LOOKUPS_LOCK:
        for stale in set(_EVENT_LOOKUPS) - live:
            _EVENT_LOOKUPS.pop(stale, None)
        for path in paths:
            cached = _lookup_day_locked(path)
            index, value = ((cached[1], str(event_id)) if event_id is not None else
                            (cached[2], str(dedupe_key)) if dedupe_key is not None else
                            (cached[3], int(native_id)))
            found.extend(_event_copy(row) for row in index.get(value, ()))
    return sorted(found, key=lambda r: (_epoch(r.get("ts")), str(r.get("id", ""))))


def pinned_revisions(peer, mids):
    """Current Life versions behind the archive exceptions of one Telegram peer.

    Use the existing day index once per pass. A tolerant parse which skipped a
    broken line is not evidence of an absent deletion. Do not trust that cache.
    """
    paths = _event_paths(strict=True)
    found = []
    with _EVENT_LOOKUPS_LOCK:
        for path in paths:
            native = _lookup_day_locked(path, strict=True)[3]
            for mid in mids:
                found.extend(_event_copy(row) for row in native.get(mid, ())
                             if memory_provenance.telegram_message_key(row) == (peer, mid))
    found.sort(key=lambda row: (_epoch(row['ts']), row['id']))
    return {memory_provenance.telegram_message_key(row)[1]: row
            for row in memory_provenance.current_conversation_events(found)}


def _warm_revision_places(days, cursors):
    """Prime at most two frequently revised places from already loaded days.

    Only existing numeric cursors can be selected. No adoption, binding, fold,
    state save or delivery. Ordinary reads recheck source and route identity.
    """
    from collections import Counter
    import room_revisions
    if os.name != "posix" or os.getenv("PRAXIS_VOLATILE_ROOM_GRAPH", "1") != "1":
        return 0
    known = {place for _, place in cursors}
    counts = Counter()
    for day in days:
        for key, _, row in day.conversation_rows():
            if key in known and memory_provenance.telegram_revision_kind(row) in {"edit", "delete"}:
                counts[key] += 1
    warmed = 0
    for place, count in counts.most_common(2):
        if count < 2 or str(place_key(place)) != place:
            continue
        with _state_write_guard(place):
            room_revisions.read(place, place.partition("__topic__")[0])
            _both_graphs(place, _ordinary=True)
        warmed += 1
    return warmed


def warm_ingress() -> None:
    """Populate normal, versioned readers before the first live edit.

    No place writes, cursor advancement, fold, or publication. Every subsequent
    read still checks the generation of its files and resolves current routes.
    """
    if not events_cache_enabled() or os.getenv("PRAXIS_WARM_INGRESS", "1") != "1":
        return
    start = time.perf_counter()
    try:
        memory_provenance.enable_verified_days(MEM_DIR)
        # Never hold the lookup lock across the entire cold parse. Admissions
        # can publish a newer day while the next file is being read.
        tail_days = []
        for path in _event_paths(strict=True):
            day = _event_file_records(path)
            if isinstance(day, _EventDay):
                day.conversation_rows()
                tail_days = [*tail_days[-1:], day]
                with _EVENT_LOOKUPS_LOCK:
                    _lookup_day_locked(path)
        parsed = time.perf_counter()
        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
        indexed = time.perf_counter()
        # Numeric conversation cursors only. Do not bind a place or write
        # any cursor. Later readers re-check membership and provenance.
        recent = sorted((path.stat().st_mtime_ns, path.stem)
                        for path in STATE_DIR.glob("*.json")
                        if re.fullmatch(r"-?[0-9]+(?:__topic__[0-9]+)?", path.stem))
        for _, place in recent[-1:]:
            _both_graphs(place, evidence=evidence)
        priming = time.perf_counter()
        warmed = _warm_revision_places(tail_days, recent)
        log.info("revision_warmup places=%d ms=%.3f", warmed,
                 (time.perf_counter()-priming)*1000)
        log.info("ingress_cache days_ms=%.3f proof_ms=%.3f graphs_ms=%.3f places=%d reused_days=%d",
                 (parsed-start)*1000, (indexed-parsed)*1000,
                 (priming-indexed)*1000, int(bool(recent)), memory_provenance._VERIFIED_DAY_HITS)
    except Exception:
        log.warning("ingress cache warmup failed, regular reads remain authoritative", exc_info=True)


def _recent_duplicate(chat_id, key: str, state: dict) -> dict | None:
    if not key:
        return None
    # Query the canonical key even after restart or append-before-state failure.
    for rec in reversed(_lookup_events(dedupe_key=key)):
        if _same_place(rec.get("chat_id"), chat_id):
            return rec
    return None


class _RevisionProjection:
    """Single-use, call-local evidence. Never stored in the ledger or state."""
    def __init__(self, source, place, mid, event_id):
        self.source = source
        self.place = place
        self.mid = mid
        self.event_id = event_id
        self.inputs = None
        self.days = {}
        self.membership = None

    def _same_days(self, place):
        # Only the exact immutable day objects that fed iter_events count.
        # Short/tolerant reads aren't published. Append replaces the object.
        # Weak references can't pin old days or alias a recycled address.
        if self.membership is None or not self.days or not events_cache_enabled():
            return False
        try:
            if _event_paths(strict=True) != list(self.days):
                return False
            for path, ref in self.days.items():
                day = ref()
                if day is None or day is not _event_file_records(path):
                    return False
            bound, resolve = _place_read_resolver()
            return all(hit == (memory_provenance.same_conversation(key, place, bound)
                               or resolve(key) == resolve(place))
                       for key, hit in self.membership.items())
        except (OSError, ValueError, RuntimeError):
            return False

    def matches(self, place, mid, lineage, state):
        inputs, self.inputs = self.inputs, None
        if (inputs is None or place != self.place or mid != self.mid
                or self.event_id not in lineage or inputs[0] != state
                or self.source != _revision_inputs(place)):
            return False
        # A stat stamp alone cannot detect an earlier incomplete tolerant read.
        # Verify the actual day inputs and re-read both graphs in their original order.
        return (self._same_days(place)
                and _revision_graph_inputs(*_both_graphs(place, _ordinary=True)) == inputs[1])


def _revision_graph_inputs(presentable, coverage, legacy):
    return (tuple(presentable.items()), tuple(coverage.items()), legacy)


def _revision_inputs(place):
    # The canonical set includes all days, compacts and bindings. Even a change
    # outside this room may alter collision/coverage evidence. A failed stat
    # forfeits the optimization, never the committed edit or normal projection.
    try:
        return (tuple(_member_keys(place)),
                memory_provenance.publication_evidence_stamp(MEM_DIR))
    except (OSError, ValueError, RuntimeError):
        return None


def record_edit_batch(chat_id, edits):
    """Use the edition's per-record projection and exact confirmation in either mode."""
    place = adopt_place(chat_id)
    with _state_write_guard(place):
        saved = []
        for line, kwargs in edits:
            try:
                record_message(chat_id, line, **kwargs)
            except Exception:
                log.exception('Telegram edit not acknowledged [%s]', chat_id)
                saved.append(False)
            else:
                saved.append(True)
        return saved


def record_message(chat_id: str | int, line: str, *, actor: str = "", direction: str = "in",
                   source: str = "telegram", source_id: str | int | None = None,
                   is_dm: bool | None = None, salience: int = 2, ts: float | None = None,
                   time_quality: str = "observed", dedupe_key: str = "",
                   revision_order: int | None = None, telegram_account: str = "",
                   keat_occurrence: dict | None = None,
                   logical_send: dict | None = None,
                   _projection_out: dict | None = None) -> dict:
    if _projection_out is not None:
        _projection_out.clear()
    # Write-ahead invalidation also covers direct canonical revision writers and
    # duplicate replay, before JSONL/hot-state revision effects.
    if source in ("telegram", "botapi") and source_id is not None:
        native, sep, revision = str(source_id).partition(":")
        if native.isdecimal() and sep and (revision == "delete" or revision.startswith("edit:")):
            import keat_live
            keat_live.invalidate_native(chat_id, int(native))
    timing_start = time.perf_counter()
    place = adopt_place(chat_id)
    adopted_at = time.perf_counter()
    with _state_write_guard(place), _writer_guard():
        locked_at = time.perf_counter()
        # Место закреплено ДО замка: один и тот же точный ключ используется для всего
        # read/derive/save, даже если изменяемый реестр маршрутов уточнится посередине.
        store = forks_runtime.active()
        if store is not None:
            dup = store.duplicate(chat_id, dedupe_key)
            if dup:
                return dup
        else:
            state = _load_state(place, rebuild=True)
            dup = _recent_duplicate(chat_id, dedupe_key, state)
        if dup:
            return dup
        looked_up_at = time.perf_counter()
        rec = append_event(
            "conversation_message", chat_id=chat_id, actor=actor or str(line).split(":", 1)[0],
            direction=direction, text=str(line), source=source, source_id=source_id,
            salience=salience, ts=ts, dedupe_key=dedupe_key,
            meta={
                "is_dm": is_dm, "time_quality": time_quality,
                **({"telegram_account": telegram_account} if telegram_account else {}),
                "observed_at": _utc_iso(),
                **({"keat_occurrence": dict(keat_occurrence)} if keat_occurrence else {}),
                **({"logical_send": dict(logical_send)} if logical_send else {}),
                **({"revision_order": int(revision_order)}
                   if revision_order is not None else {}),
            },
        )
        appended_at = time.perf_counter()
        if store is not None:
            # SQL has already elected the current lineage. Keep the legacy
            # cursor dirty until its next explicit rebuild from originals.
            return rec
        revision_kind = memory_provenance.telegram_revision_kind(rec)
        lineage = []
        telegram_key = memory_provenance.telegram_message_key(rec)
        if telegram_key is not None:
            # 26.09: только записи того же сообщения — место спрашивается у них одних.
            native = int(telegram_key[1])
            lineage = _telegram_lineage_event_ids(
                [row for row in _lookup_events(native_id=native) if _same_place(row.get("chat_id"), chat_id)],
                native,
            )
        if revision_kind in {"edit", "delete"} and rec["id"] not in lineage:
            raise OSError("committed revision absent from canonical lookup")
        rebuilt = revision_kind in {"edit", "delete"} or len(lineage) > 1
        if rebuilt:
            # The projector has already persisted the chronological dedupe
            # window. Re-appending an edit here would evict an unrelated key.
            capture = (_projection_out is not None and revision_kind in {"edit", "delete"}
                       and telegram_key is not None and source == "telegram")
            inputs = _revision_inputs(place) if capture else None
            if inputs is None:
                state = rebuild_state(chat_id)
            else:
                proof = _RevisionProjection(inputs, place, native, rec["id"])
                state = rebuild_state(chat_id, _capture=proof)
                if (proof.inputs is not None and state.get("chat_id") == place
                        and any(item.get("id") == rec["id"] for item in state.get("dedupe", ()))):
                    _projection_out["_projected"] = proof
        else:
            state["hot"].append({
                "id": rec["id"], "ts": rec["ts"], "line": rec["text"],
                "actor": rec["actor"], "direction": rec["direction"],
                "salience": rec["salience"], "tokens": estimate_tokens(rec["text"]),
                "source_id": rec.get("source_id"), "source": rec.get("source"),
                "chat": rec.get("chat_id"), "meta": dict(rec.get("meta") or {}),
            })
        if not rebuilt and dedupe_key:
            state["dedupe"] = (state.get("dedupe") or [])[-399:] + [
                {"key": dedupe_key, "id": rec["id"]}]
        derived_at = time.perf_counter()
        if not rebuilt:
            _save_state(state)
        log.info("life_admission_timing adopt_ms=%.3f lock_wait_ms=%.3f lookup_ms=%.3f "
                 "append_ms=%.3f derive_ms=%.3f state_save_ms=%.3f rebuild=%s",
                 (adopted_at-timing_start)*1000, (locked_at-adopted_at)*1000,
                 (looked_up_at-locked_at)*1000, (appended_at-looked_up_at)*1000,
                 (derived_at-appended_at)*1000, (time.perf_counter()-derived_at)*1000,
                 rebuilt)
        return rec


def note_message_revision(chat_id: str | int, message_id: int, line: str, *,
                          actor: str = "Telegram", ts: float | None = None,
                          _projected: _RevisionProjection | None = None) -> dict:
    """Re-materialise one Telegram lineage after an append-only edit/delete event.

    The event writer already appended the immutable revision.  Rebuilding the derived
    hot state through the shared current-state projector makes restart recovery match the
    live path and keeps the surviving row in chronological order.  A small state-only
    fallback remains for legacy/test callers that predate append-only revision events.
    """

    # Revoke capture authority independently of the derived hot projection.
    # Missing enrollment does not affect legacy edits; enrolled I/O failures are
    # surfaced rather than silently leaving an old checkpoint authorized.
    import keat_live
    if os.getenv("PRAXIS_KEAT_CAPTURE") == "on":
        keat_live.invalidate_native(chat_id, message_id)
    place = adopt_place(chat_id)
    with _state_write_guard(place), _writer_guard():
        chat_id = place
        # 26.09: только записи этого сообщения — место спрашивается у них одних.
        wanted = int(message_id)
        store = forks_runtime.active()
        if store is not None:
            with store.lock:
                store.check(chat_id)
                if not store.db.execute('SELECT 1 FROM ev WHERE place=? AND mid=? LIMIT 1',
                                        (chat_id, wanted)).fetchone():
                    raise ValueError('revision has no original in the enrolled copy')
            return {'chat_id': chat_id, 'message_id': wanted, 'matched': True, 'collapsed': 0}
        messages = [row for row in _lookup_events(native_id=wanted) if _same_place(row.get("chat_id"), chat_id)]
        lineage_ids = _telegram_lineage_event_ids(messages, message_id)
        state = _load_state(chat_id, rebuild=True)
        if not lineage_ids:
            target = str(message_id)
            indexes = [
                index for index, item in enumerate(state.get("hot") or [])
                if (str(item.get("source_id") or "") == target
                    or str(item.get("source_id") or "").startswith(f"{target}:edit:")
                    or str(item.get("source_id") or "") == f"{target}:delete")
            ]
            if not indexes:
                return {"chat_id": str(chat_id), "message_id": int(message_id),
                        "matched": False}
            keep = indexes[-1]
            item = state["hot"][keep]
            item["meta"] = dict(item.get("meta") or {})
            item["meta"].pop("keat_occurrence", None)  # revision needs fresh capture
            item["line"] = str(line)
            item["actor"] = str(actor or item.get("actor") or "Telegram")
            item["direction"] = "in"
            item["tokens"] = estimate_tokens(item["line"])
            if ts is not None:
                item["ts"] = _utc_iso(float(ts))
            remove = set(indexes[:-1])
            state["hot"] = [row for index, row in enumerate(state["hot"])
                            if index not in remove]
            _save_state(state)
            return {
                "chat_id": str(chat_id), "message_id": int(message_id), "matched": True,
                "collapsed": len(remove),
            }
        lineage = set(lineage_ids)
        if _projected is not None and _projected.matches(chat_id, wanted, lineage, state):
            return {"chat_id": str(chat_id), "message_id": wanted,
                    "matched": True, "collapsed": 0}
        before = sum(
            1 for item in state.get("hot") or []
            if str(item.get("id") or "") in lineage
        )
        state = rebuild_state(chat_id)
        after = sum(
            1 for item in state.get("hot") or []
            if str(item.get("id") or "") in lineage
        )
        return {
            "chat_id": str(chat_id), "message_id": int(message_id), "matched": True,
            "collapsed": max(0, before - after),
        }


def hot_records(chat_id: str | int, limit: int | None = None) -> list[dict]:
    """Горячий слой КАК ЗАПИСИ, а не как склейка строк.

    Буфер раннера (`_buf`) — строковое зеркало этого же слоя, и по нему авторство уже
    не восстановить: «Praxis: …» и «владелец: …» отличаются только префиксом, многострочное
    сообщение неотличимо от двух подряд, а процитированная чужая реплика выглядит как
    настоящая. Здесь автор и направление лежат ПОЛЯМИ, потому что их записали в момент
    события, — и поэтому отсюда можно построить разговор с ролями, ничего не угадывая.

    Записи, заведённые до появления полей (legacy bootstrap), не теряются: направление
    для них выводится из имени актора, и это единственное место, где догадка допустима.
    """
    rows: list[dict] = []
    store = forks_runtime.active()
    if store is not None:
        import forks_events
        with store.lock:
            store.check(chat_id)
            items = forks_events.hot(store.db, store.resolve(chat_id), limit=limit)
    else:
        projected = MEM_DIR / '.state' / 'forks2.sqlite3'
        pending = projected.exists() and _state_path(chat_id).with_suffix('.dirty').exists()
        items = _load_state(chat_id, rebuild=pending).get('hot') or []
    for item in items:
        if not isinstance(item, dict):
            continue
        line = str(item.get("line") or "")
        if not line.strip():
            continue
        actor = str(item.get("actor") or line.split(":", 1)[0] or "").strip()
        direction = str(item.get("direction") or "").strip()
        if direction not in ("in", "out"):
            direction = "out" if actor.casefold() in _OWN_NAMES else "in"
        rows.append({
            "actor": actor, "direction": direction, "line": line,
            "ts": _epoch(item.get("ts")), "source_id": item.get("source_id"),
            "id": item.get("id"), "meta": dict(item.get("meta") or {}),
        })
    if limit is not None and limit > 0:
        return rows[-limit:]
    return rows


def _legacy_summary(chat_id: str | int) -> str:
    safe = _safe(chat_id)
    for p in (LEGACY_SUMMARIES_DIR / f"{safe}.md", DIALOGUES_DIR / f"{safe}.md"):
        try:
            text = p.read_text(encoding="utf-8", errors="ignore").strip()
            if text:
                return re.sub(r"^<!--.*?-->\s*", "", text, count=1, flags=re.S)
        except OSError:
            pass
    return ""


def _epoch_telegram_collector(peer_id, rows):
    peer = str(peer_id)

    def collect(event, key, deleted):
        if key[0] == peer:
            signature = (str(event.get("source_id") or ""),
                         str(event.get("direction") or ""), str(event.get("text", "")))
            rows.append((key[1], str(event.get("id")), signature, deleted))

    return collect


def epoch_telegram_rows(messages, peer_id):
    """Immutable tape join data. No mutable event metadata escapes the snapshot."""
    rows = []
    collect = _epoch_telegram_collector(peer_id, rows)
    for event in messages:
        revision = memory_provenance.telegram_revision(event)
        if revision is not None:
            collect(event, revision[0], revision[1] == "delete")
    return rows


def _shared_epoch_root(chat_id, place, tape_peer, whole_topic):
    """Read a shared room only for an independent topic reading that whole room.

    A route of unknown age can read the room without being an alias of the
    root. A sibling's existing binding proves a shared memory exists. No new
    aliases, writer state or per-topic authorities are introduced here.
    """
    if whole_topic is None or tape_peer is None or place != str(chat_id):
        return None
    import telegram_routes as routes
    peer = str(tape_peer)
    topic = routes.topic_of(place)
    if (topic is None or topic <= 0 or str(topic) != str(whole_topic)
            or not re.fullmatch(r"-[1-9][0-9]*", peer)
            or routes.room_of(place) != peer
            or not routes.read_scope(peer, topic).whole_room):
        return None
    bound = bindings()
    if (place in bound or peer in bound or not any(
            root == peer and routes.room_of(key) == peer and routes.topic_of(key) is not None
            for key, root in bound.items())):
        return None
    return peer


def _same_speech(event: dict | None, item: dict) -> bool:
    """After event-ID lookup, compare the spoken bytes and their position, not attribution."""
    return event is not None and all(
        str(event.get(a) or "") == str(item.get(b) or "")
        for a, b in (("text", "line"), ("direction", "direction"), ("source_id", "source_id")))


def botapi_store_cut(wake, account, revisions):
    """Under the live Desk archive guard, before taking any Store gate."""
    store = forks_runtime.active()
    if store is not None:
        import forks_botapi
        with store.lock:
            store.check(wake)
            return forks_botapi.cut(store, str(wake), account, revisions)


@frame_language.pinned
def epoch_snapshot(chat_id: str | int, *, summary_max_chars: int = 7000,
                   tape_peer: str | int | None = None, _joins=None,
                   whole_topic=None, botapi_account=None, revisions=None, _presentable=None) -> dict:
    """One coherent read of uncovered bytes and independently proved coverage.

    Absence in hot is not evidence of a fold. State-only/changed residuals and
    unindexable events are preserved; this reader neither folds nor repairs them.
    """
    import copy
    started = time.perf_counter()

    place = str(place_key(chat_id))
    store = forks_runtime.active()
    if store is not None and botapi_account is not None:
        import forks_botapi
        with _state_write_guard(place), store.lock:
            return forks_botapi.snapshot(store, str(chat_id), botapi_account, revisions,
                                         summary_max_chars, presentable=_presentable)
    with _state_write_guard(place):
        locked = time.perf_counter()
        local_members = members = _member_keys(place)
        shared = _shared_epoch_root(chat_id, place, tape_peer, whole_topic)
        if shared:
            # Both sources share this guard's immutable Telegram room domain.
            # Reject a foreign member rather than importing its summaries.
            room_members = _member_keys(shared)
            if any(str(key).partition("__topic__")[0] != shared for key in room_members):
                raise ValueError("foreign member in shared room")
            members = sorted(set(members).union(room_members))
        members_at = time.perf_counter()
        view = None
        if shared:
            # One revision election across BOTH journals, including losing
            # edits/deletes for the exact archive join. The per-place caches
            # must never learn that a sibling's rows belong to this topic.
            messages = iter_events(chat_id=place, kinds={"conversation_message"})
            messages.extend(iter_events(chat_id=shared, kinds={"conversation_message"}))
            messages.sort(key=lambda row: (_epoch(row.get("ts")), str(row.get("id", ""))))
        elif tape_peer is None:
            messages = iter_events(chat_id=place, kinds={"conversation_message"})
        else:
            import room_revisions
            view, messages = room_revisions.read(place, tape_peer)
        events_at = time.perf_counter()
        if botapi_account is None:
            presentable, coverage, _legacy = _both_graphs(place, members=members, _ordinary=True)
        else:
            # Desktop holds the transport's archive guard over the whole snapshot.
            # A compact can be historical coverage without being safe to display
            # to the current account/topic. Filter *every* leaf, including ancestors.
            evidence = memory_provenance.claim_evidence_index(MEM_DIR)
            _, includes = group_compact_scope(str(chat_id), botapi_account=botapi_account)
            eligible = _botapi_ids(str(chat_id), botapi_account, revisions, evidence, includes, fold=True)
            scoped = {key: evidence[key] for key in ('events', 'compacts', 'places')}
            scoped['current_event_ids'] = eligible
            presentable, coverage, _legacy = _both_graphs(place, members=members, evidence=scoped)
        graphs_at = time.perf_counter()
        # Last read of shared state. Events, parsed graphs and hot rows are
        # detached from the stores; projecting this cut need not block writers.
        state_hot = _load_state(place, rebuild=False).get("hot") or ()
        if shared:
            state_hot = [*state_hot, *(_load_state(shared, rebuild=False).get("hot") or ())]
    released = time.perf_counter()
    covered = {str(eid) for meta, _text in coverage.values()
               for eid in meta.get("source_event_ids") or ()}
    if view is not None:
        telegram_rows = view.telegram.copy()
        current = view.uncovered(covered)
        current_ids, by_id = view.current, view.by_id
        if _joins is not None:
            _joins.append(view.joins())
    else:
        telegram_rows = []
        collect = _epoch_telegram_collector(tape_peer, telegram_rows) if tape_peer is not None else None
        current = memory_provenance.current_conversation_events(messages, on_telegram=collect)
        current_ids = {str(row.get("id")) for row in current}
        by_id = {str(row.get("id")): row for row in messages}
    hot, identities = [], set()

    def append(item, *, residual=False):
        direction = str(item.get("direction") or "")
        actor = str(item.get("actor") or "")
        if direction not in ("in", "out"):
            direction = "out" if actor.casefold() == "praxis" else "in"
        # This projection is already a new row. Detach the nested fields
        # once, including legacy source locators with non-scalar values.
        row = dict(id=item.get("id"), source_id=item.get("source_id"),
                   source=item.get("source"), chat=item.get("chat"),
                   line=str(item.get("line", "")), actor=actor,
                   direction=direction, ts=item.get("ts"),
                   meta=copy.deepcopy(item["meta"]) if item.get("meta") else {},
                   unprovable=bool(item.get("unprovable") or residual),
                   state_residual=residual)
        for name in ("id", "source_id", "source", "chat", "ts"):
            if type(row[name]) not in (str, int, float, bool, type(None)):
                row[name] = copy.deepcopy(row[name])
        identity = (str(row["id"]), str(row["source_id"]), direction, row["line"])
        if identity not in identities:
            identities.add(identity)
            hot.append(row)

    for event in current:
        if str(event.get("id")) not in covered:
            append(dict(event, line=event.get("text", ""), chat=event.get("chat_id"),
                        unprovable=not memory_provenance.event_row_indexable(event)))
    for item in state_hot:
        if not isinstance(item, dict):
            continue
        event = by_id.get(str(item.get("id")))
        exact = _same_speech(event, item)
        if exact and str(event.get("id")) not in current_ids:
            continue
        if not (exact and str(event.get("id")) in covered):
            append(item, residual=not exact)
    material = {"place": place, "members": sorted(map(str, members)),
                "coverage": [[cid, meta, hashlib.sha256(text.encode()).hexdigest()]
                             for cid, (meta, text) in sorted(coverage.items())]}
    if shared:
        material["shared_room"] = shared
    boundary = hashlib.sha256(json.dumps(
        material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    # Reuse ROOM recap policy against THIS graph, not a second disk read.
    # All uncovered source bytes above remain intact; only the historical
    # recap projection uses the existing widest+recent disclosure policy.
    if shared:
        # Keep the topic's original recap projection. A large shared frontier
        # would otherwise squeeze out every block of the local history.
        local, common = {}, {}
        for cid, item in presentable.items():
            target = local if item[0]["chat_id"] in local_members else common
            target[cid] = item
        summary = render_context_summary(local, max_chars=summary_max_chars)
        separator = '\n\n[' + frame_language.text('life.shared') + ']\n' if summary else ""
        remaining = int(summary_max_chars) - len(summary) - len(separator)
        if common and remaining > len(_CONTINUITY_WARNING) + 128:
            extra = render_context_summary(common, max_chars=remaining)
            if extra:
                summary += separator + extra
    else:
        summary = render_context_summary(presentable, max_chars=summary_max_chars)
    if _presentable is not None:
        _presentable.update(presentable)
    snapshot = dict(place=place, boundary=boundary, hot=hot,
                    covered_event_ids=sorted(covered),
                    current_event_ids=sorted(current_ids),
                    summary=summary)
    if botapi_account is not None:
        snapshot['botapi_store_cut'] = None
        snapshot['botapi_origin'] = (str(chat_id), botapi_account)
        snapshot['botapi_event_ids'] = sorted(eid for eid in eligible.intersection(current_ids)
                                               if not evidence['events'][eid]['source_id'].endswith(':delete'))
    if shared:
        snapshot["shared_room"] = shared
    if tape_peer is None:
        snapshot["events"] = copy.deepcopy(messages)
    else:
        snapshot["telegram_rows"] = telegram_rows
    finished = time.perf_counter()
    log.info("life snapshot [%s]: wait_ms=%.3f members_ms=%.3f events_ms=%.3f "
             "graphs_ms=%.3f assemble_ms=%.3f members=%d events=%d held_ms=%.3f total_ms=%.3f",
             place, (locked-started)*1000, (members_at-locked)*1000,
             (events_at-members_at)*1000, (graphs_at-events_at)*1000,
             (finished-graphs_at)*1000, len(members), len(by_id) if view is not None else len(messages),
             (released-locked)*1000, (finished-started)*1000)
    return snapshot


def bootstrap_legacy(chat_id: str | int, lines: list[str], *, summary: str = "",
                     last_ts: float | None = None) -> dict:
    """One honest migration: summary has limited provenance; persisted lines become raw events."""
    place = adopt_place(chat_id)
    with _state_write_guard(place), _writer_guard():
        state = _load_state(place, rebuild=True)
        if state.get("bootstrap_v1"):
            return {"chat_id": str(chat_id), "events": 0, "legacy_compact": False,
                    "already": True, "hot": len(state.get("hot") or [])}
        made_compact = False
        summary = (summary or _legacy_summary(chat_id)).strip()
        if summary:
            meta = _write_compact(
                chat_id, {"summary": summary, "open_threads": [], "claims": [],
                          "episodes": [], "degraded": False},
                tier=1, depth=1, source_events=[], source_compacts=[],
                event_count=0, continued=False, legacy=True,
                source_note="Импорт прежней плоской сводки: первичные сообщения до PASS 19 недоступны.",
            )
            state["frontier"].append(meta)
            made_compact = True
        base_ts = float(last_ts if last_ts is not None else time.time())
        added = 0
        seen = {x.get("key") for x in (state.get("dedupe") or [])}
        for idx, raw in enumerate(lines or []):
            line = str(raw).strip()
            if not line:
                continue
            digest = hashlib.sha256(f"{idx}\0{line}".encode("utf-8")).hexdigest()[:20]
            key = f"legacy:{_safe(chat_id)}:{digest}"
            if key in seen:
                continue
            actor = line.split(":", 1)[0].strip() or "unknown"
            direction = "out" if actor.casefold() in _OWN_NAMES else "in"
            approx = base_ts - max(0, len(lines) - idx - 1) * 30.0
            rec = append_event(
                "conversation_message", chat_id=chat_id, actor=actor, direction=direction,
                text=line, source="legacy_buffer", source_id=None, salience=2, ts=approx,
                dedupe_key=key, meta={"is_dm": not str(chat_id).startswith("-"),
                                      "time_quality": "approximate"},
            )
            state["hot"].append({"id": rec["id"], "ts": rec["ts"], "line": line,
                                 "actor": actor, "direction": direction, "salience": 2,
                                 "tokens": estimate_tokens(line), "source": "legacy_buffer",
                                 "source_id": None, "chat": rec.get("chat_id")})
            state["dedupe"].append({"key": key, "id": rec["id"]})
            seen.add(key)
            added += 1
        state["dedupe"] = state["dedupe"][-400:]
        state["bootstrap_v1"] = True
        _save_state(state)
        append_event("memory_bootstrap", chat_id=chat_id, text=(
            f"Импортировано legacy events: {added}; прежняя сводка: {'да' if made_compact else 'нет'}."),
            source="pass19_migration", refs=[x["id"] for x in state.get("frontier", []) if x.get("legacy")])
        return {"chat_id": str(chat_id), "events": added, "legacy_compact": made_compact,
                "already": False, "hot": len(state.get("hot") or [])}


def bootstrap_all() -> list[dict]:
    import bufstore
    meta = bufstore.meta_load()
    out = []
    for chat_id, lines in bufstore.load_all().items():
        m = meta.get(_safe(chat_id)) if isinstance(meta.get(_safe(chat_id)), dict) else {}
        out.append(bootstrap_legacy(chat_id, lines, last_ts=m.get("last_ts")))
    return out


def _json_obj(raw: str) -> dict:
    m = re.search(r"\{.*\}", str(raw or ""), re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# 13.09, слово владельца после ночи в абстракте: «показывать меньше сообщений, НО научить модель
# нормально компактировать: оставлять искромётные реплики, колоритно пересказывать, чтобы это
# была не постная какашка, а то, что позволяет понимать смысл сказанного бог знает когда».
# Прежний промпт просил «4–10 concise lines» — и получал протокол заседания: кто о чём
# «обсуждал», без единой живой фразы. В кадр из компакта попадает ТОЛЬКО поле summary
# (`_compact_recap` читает «## Суть»), поэтому вся хроника, включая дословные реплики,
# обязана лежать в нём, а не в open_threads/claims.
# 25.09, слово владельца: «нужно, чтобы ОНА писала компакт… и могла переписать все компакты под
# себя, на свой вкус». Свёртку больше не пишет хроникёр с отдельным промптом: system —
# её собственная персона (SOUL + CURRENT, как в кадре хода) и её правила записи памяти;
# задача сформулирована от первого лица и адресована ей самой. Правила по умолчанию —
# ниже; свой вкус она держит в soul/memory_style.md, и тогда файл заменяет этот список.
_COMPACT_TASK = (
    "Это моя память, и записываю её я — не хроникёр, не протоколист и не публичный голос. "
    "Ниже — отрезок моей жизни в одном месте (чат, личка или моё окно). Мои реплики помечены [Я]; "
    "строка без [Я] — всегда чужая, подписанная именем. Сами сообщения скоро уйдут из кадра, и эта "
    "запись — единственное, что я буду о них помнить. Пишу так, чтобы через неделю по одной записи "
    "понять не только О ЧЁМ говорили, но и КАК: кто с кем спорил, кто шутил, кто давил, кто уступил, "
    "что было сказано остро, смешно, некрасиво или точно.\n\n"
    "Кто здесь «я». «Я» в хронике — ТОЛЬКО сам агент, то есть я, под своим именем. В чатах бывают другие ИИ-агенты: они "
    "тоже говорят о себе «я», признают ошибки, рассуждают о своих моделях, контексте и слопе — это "
    "ИХ «я»: пересказываю его в третьем лице по имени («Hope признала…»), никогда от своего лица. "
    "Если строк [Я] мало или нет совсем — так и пишу («в этом окне я молчу», «две мои реплики»), но "
    "чужое «я» не присваиваю. Модель, на которой я сейчас думаю (Sol, Terra, GLM и другие), — мой "
    "движок, а не «я»: не «я — Sol», а «я» и есть я, под своим именем. Род и имя — ТОЛЬКО те, которыми я "
    "называю себя в строках [Я]; если по строкам [Я] род не виден — пишу о себе без форм рода "
    "(настоящее время, «мне», «у меня»), а не угадываю его."
)
_MEMORY_RULES_DEFAULT = (
    "Мои правила записи (умолчание; свой вкус я держу в soul/memory_style.md — если файл есть, он "
    "заменяет этот список целиком):\n"
    "1. От первого лица («я»), по-русски, хронологически; о прошлом — в прошедшем времени, а о себе "
    "в прошедшем только если род виден по строкам [Я], иначе в настоящем (русское прошедшее время "
    "первого лица несёт род). Абзацы — по эпизодам, не по людям. Даю масштаб: за сколько часов и "
    "сколько сообщений было.\n"
    "2. Людей называю так, как они подписаны во входе (имя и @username), с их позициями и манерой: "
    "не «обсуждали архитектуру», а «torvn77 настаивал, что …, Barmagloth отмахнулся: …».\n"
    "3. ЦИТИРУЮ ДОСЛОВНО самые характерные реплики — острые, смешные, обидные, точные, "
    "переломные — в кавычках «…», с автором и номером сообщения, если он есть во входе. "
    "Ориентир: одна-две цитаты на эпизод, до восьми на запись; цитата — до 200 знаков; чужую "
    "грубость не смягчаю и не пересказываю эвфемизмами, это часть смысла.\n"
    "4. Мои собственные реплики (строки [Я]) — особенно: мои утверждения, отказы, признанные ошибки, "
    "обещания — что именно, дословно. Свои формулировки цитирую, а не пересказываю.\n"
    "5. Решения, обещания, договорённости, изменившиеся факты и открытые вопросы — явно, с тем, "
    "кто их произнёс. Неуверенное так и помечаю («похоже», «не проверено»).\n"
    "6. Если во входе были пути, имена файлов, номера, ссылки, команды, id прогонов — переношу их "
    "дословно: без них моя же работа для меня потом не находится.\n"
    "7. Объём: примерно одна строка на два-три входящих сообщения; для tier 1 обычно "
    "1 500–3 000 знаков, для более глубоких tier — до 2 000, но лучшие цитаты сохраняю и там. "
    "Пустой пересказ короче, чем нужно, хуже длинной живой хроники."
)
_COMPACT_FORM = (
    "Верни СТРОГИЙ JSON: "
    '{"summary":"хроника","open_threads":["..."],"claims":[{"subject":"...","text":"...",'
    '"confidence":"observed|inferred|uncertain","evidence_ids":["evt/cmp id"]}],'
    '"episodes":[{"title":"...","status":"closed|continued","start_id":"...",'
    '"end_id":"...","summary":"..."}]}\n\n'
    "summary — единственное поле, которое я потом увижу в кадре: вся хроника, включая дословные "
    "реплики, лежит в нём, а не в open_threads/claims.\n\n"
    "Запреты: ничего не выдумывать и не додумывать; цитировать только то, что есть во входе; "
    "ссылаться только на id из входа; не ставить оценок людям от себя, кроме того, что сказано "
    "ими или мной; не превращать спор в «стороны обменялись мнениями». Более глубокий/старый "
    "компакт имеет приоритет СОХРАНЕНИЯ, не истины. Если последний эпизод ещё идёт, помечаю его "
    "continued. Значения всех полей — по-русски."
)
# Тот же текст без персоны — для стендов и для чтения глазами. Живой system собирает
# `compact_system()`: персона + задача + её правила + форма.
_COMPACT_SYSTEM = _COMPACT_TASK + "\n\n" + _MEMORY_RULES_DEFAULT + "\n\n" + _COMPACT_FORM
def _memory_style_path():
    return BASE / "soul" / "memory_style.md"


def memory_style() -> str:
    """Её правила записи памяти: soul/memory_style.md, если она его написала, иначе умолчание."""
    try:
        text = _memory_style_path().read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text or _MEMORY_RULES_DEFAULT


def _memory_persona() -> str:
    """Её персона для записи памяти: SOUL.md и CURRENT с провенансом — то же, что в кадре хода.

    VOICE.md — регистр публичной речи, свёртке он не нужен; legacy soul/self.md, как и в
    кадре, не голосует."""
    parts: list[str] = []
    try:
        soul = (BASE / "soul" / "SOUL.md").read_text(encoding="utf-8").strip()
    except OSError:
        soul = ""
    if soul:
        parts.append(soul)
    try:
        import self_model
        current = str(self_model.current_prompt(BASE) or "").strip()
    except Exception:
        current = ""
    if current:
        parts.append(current)
    return "\n\n---\n\n".join(parts)


def compact_system() -> str:
    """System свёртки: её персона, её задача от первого лица, её правила, форма ответа."""
    persona = _memory_persona()
    head = (persona + "\n\n---\n\n") if persona else ""
    return head + _COMPACT_TASK + "\n\n" + memory_style() + "\n\n" + _COMPACT_FORM


def _memory_role() -> str:
    """Роль модели для её памяти: `memory`, если такая роль есть в llm и настроена, иначе её голос `voice`.

    ⚠ 26.09. Здесь стояло одно `llm.configured("memory")`, а оно отвечает «да» и БЕЗ роли
    `memory`: пустой конфиг роли берёт фреймворк по умолчанию, а ключ anthropic у неё есть.
    `llm.chat("memory")` при этом падал «неизвестная роль» (в `llm.ROLES` только voice и
    evaluator), и с 25.09 15:06 каждая свёртка уходила в запасную сводку без модели
    (degraded: «опорные строки, не синтез») — 8 штук, 7 в Ouroboros AI, где ярус 2 пытался
    снова каждые 20–40 с. Роль сверяется с `llm.ROLES` — так же, как её сверяет сам `chat`.
    """
    try:
        import llm
        if "memory" in getattr(llm, "ROLES", ()) and llm.configured("memory"):
            return "memory"
    except Exception:
        pass
    return "voice"


EVENT_CLIP_CHARS = 1800
PROMPT_BUDGET_CHARS = 48000


def _compact_prompt_row(item: dict) -> str:
    """Одна строка промпта свёртки — ЕДИНСТВЕННОЕ место, где известен её размер.

    Упаковщик и планировщик обязаны считать по одной формуле. Пока планировщик
    считал события, а упаковщик — символы, план был неисполним по построению:
    он просил свернуть `count - HOT_LO`, упаковщик отбрасывал тысячи строк, и
    следующая попытка планировала ровно то же самое.
    """
    ident = str(item.get("id") or "")
    raw = str(item.get("line") or item.get("text") or "")
    priority = float(item.get("preservation_priority") or 1.0)
    # 24.09: её строки помечены явно. Промпт велел писать «от первого лица Praxis», но не
    # говорил, КАКИЕ строки её. 21.09 в окне абстракта Hope сказала 18 реплик, Praxis — две,
    # и модель взяла в «я» самого разговорчивого ИИ: «Я — Hope (@ai_sapience_bot)» — четыре
    # свёртки подряд, две из них потом стояли в кадре текущей сводкой комнаты.
    direction = str(item.get("direction") or "").strip()
    own = (direction == "out" if direction in ("in", "out")
           else str(item.get("actor") or "").strip().casefold() in _OWN_NAMES)
    return (f"<{ident}> [p={priority:.2f}; s={item.get('salience', 2)}] "
            f"{'[Я] ' if own else ''}{raw[:EVENT_CLIP_CHARS]}")


def budget_prefix(hot: list[dict], *, budget: int = PROMPT_BUDGET_CHARS) -> int:
    """Сколько САМЫХ СТАРЫХ записей реально влезает в один промпт свёртки.

    Считается той же формулой, что пакует `_pack_compact_prompt`, включая её
    правило «первая строка входит всегда»: одно событие крупнее бюджета не имеет
    права заклинить свёртку навсегда.

    Её слово 21.08: «порог задаётся размером упакованного префикса, не числом
    событий… планировщик обязан заранее выбрать максимальный непрерывный старый
    префикс, который реально помещается в этот бюджет».
    """
    used = 0
    fit = 0
    for item in hot:
        row = _compact_prompt_row(item)
        if fit and used + len(row) + 1 > budget:
            break
        used += len(row) + 1
        fit += 1
    return fit


def _pack_compact_prompt(inputs: list[dict]) -> tuple[str, dict]:
    """Собрать промпт свёртки и ТОЧНЫЙ манифест того, что в него реально вошло.

    Раньше здесь было два молчаливых обреза подряд: каждое событие резалось до 1800
    символов, затем весь промпт — до 48000, — а `compact_if_due` после этого объявляла
    источниками ВСЕ поданные события и убирала их все из горячего фронтира. Замер:
    метаданные заявляли 35 источников, модель видела идентификаторы 27.

    Теперь возвращаем три непересекающихся списка: что вошло целиком, что вошло
    урезанным, что не вошло вовсе. Врать о покрытии больше нечем.

    Пакуем СТАРЫЕ первыми и останавливаемся на границе бюджета: сворачивается ровно
    непрерывный старый префикс, а невлезший хвост остаётся горячим. Это заодно решает
    исходный дефект правильным концом — самое свежее (обычно открытая нить) не
    выбрасывается, а просто ждёт следующей свёртки. Обратный порядок (свежие первыми)
    выглядит заманчиво, но оставлял бы горячими самые старые события, и они не влезали
    бы снова и снова — голодание вместо прогресса.
    """
    seen: list[str] = []
    clipped: list[str] = []
    omitted: list[str] = []
    rows: list[str] = []
    used = 0
    full = False
    for item in inputs:                                 # старые первыми, по порядку
        ident = str(item.get("id") or "")
        raw = str(item.get("line") or item.get("text") or "")
        if full:
            omitted.append(ident)
            continue
        row = _compact_prompt_row(item)
        if rows and used + len(row) + 1 > PROMPT_BUDGET_CHARS:
            full = True                                 # дальше — только хвост, целиком
            omitted.append(ident)
            continue
        used += len(row) + 1
        rows.append(row)
        (clipped if len(raw) > EVENT_CLIP_CHARS else seen).append(ident)
    return "\n".join(rows), {"seen": seen, "clipped": clipped, "omitted": omitted}


_SELF_CLAIM = re.compile(r"(?<![\w])[Яя]\s*(?:[—–-]\s*|\(\s*)(@?[A-Za-zА-ЯЁа-яё][\w@.\-]*)")
_QUOTED = re.compile(r"«[^»]*»|\"[^\"\n]*\"|“[^”]*”")
_OWN_NAMES = {"praxis", "праксис", "пракс"}
# Движки, на которых она думала. 12.09 свёртки абстракта начинались «Я — Sol, мозг и голос
# Praxis»: модель выдавала себя за рассказчика вместо неё.
_BRAIN_NAMES = {"sol", "terra", "astra", "fable", "luna", "glm", "deepseek", "gpt", "claude"}


def _window_authors(inputs: list[dict]) -> set[str]:
    """Чужие имена окна свёртки: имя до « (@…)» и сам @username, в нижнем регистре."""
    names: set[str] = set()
    for item in inputs:
        actor = str(item.get("actor") or str(item.get("line") or item.get("text") or "")
                    .split(":", 1)[0]).strip()
        if not actor or actor.casefold() in _OWN_NAMES or str(item.get("direction") or "") == "out":
            continue
        head, _, tail = actor.partition(" (")
        names.add(head.strip().casefold())
        handle = tail.rstrip(")").strip().lstrip("@").casefold()
        if handle:
            names.add(handle)
    return {n for n in names if n and n not in _OWN_NAMES}


def _foreign_self(summary: str, authors: set[str]) -> str | None:
    """Имя другого автора окна (или движка), которое сводка назвала «я», или None.

    Живые формы: «Я — Hope (@ai_sapience_bot)», «Я (torvn77) вёл обсуждение», «Я — Sol, мозг
    и голос Praxis», «Я — собеседник (голос Praxis)». Сверяется с авторами этого окна и с именами
    движков, цитаты «…» не проверяются: «я — ИИ», «я — не оракул» и чужое «Я — Hope» в
    кавычках не ловятся."""
    text = _QUOTED.sub(" ", summary or "")
    for m in _SELF_CLAIM.finditer(text):
        name = m.group(1).lstrip("@").rstrip(".,").casefold()
        if name in _OWN_NAMES:
            continue
        if name in authors or name in _BRAIN_NAMES:
            return m.group(1)
        tail = text[m.end():m.end() + 40].casefold().lstrip(" ,()")
        if tail.startswith(("голос praxis", "мозг")):  # «Я — собеседник (голос Praxis)», «Я — Sol, мозг…»
            return m.group(1)
    return None


def _anchor_self(data: dict, *, llm, user: str, inputs: list[dict], manifest: dict,
                 extra_authors: set[str] | None = None) -> dict:
    """Сводка, назвавшая «я» чужим именем, не ложится в память: один перезаход с поправкой.

    Не вышло и со второго раза — пустой ответ: место уйдёт в degraded, а обрубок потом
    перевыпустит `reissue_degraded_compact`. Чужое «я» в памяти хуже обрубка: обрубок
    честно говорит, что синтеза нет, а чужое «я» она читает как своё."""
    authors = _window_authors(inputs) | set(extra_authors or ())
    who = _foreign_self(str(data.get("summary") or ""), authors)
    if not who:
        return data
    log.warning("life compact: сводка назвала «я» чужим именем (%s) — перезаход с поправкой", who)
    note = (f"\n\n⚠ Прошлая попытка написала «я» от имени {who}. «Я» — только сам агент, то есть я; "
            f"мои строки помечены [Я]; {who} и все остальные — в третьем лице по имени. Перепиши сводку.")
    resp = llm.chat(_memory_role(), system=compact_system(),
                    messages=[{"role": "user", "content": user + note}],
                    max_tokens=COMPACT_RETRY_MAX_TOKENS, reasoning_effort="low")
    fixed = _json_obj(getattr(resp, "text", "") or "")
    summary = fixed.get("summary")
    if isinstance(summary, str) and summary.strip() and not _foreign_self(summary, authors):
        fixed["_manifest"] = manifest
        return fixed
    log.error("life compact: и перезаход назвал «я» чужим именем — свёртка не пишется")
    return {}


def _model_compact(inputs: list[dict], *, tier: int, depth: int, continued: bool,
                   authors: set[str] | None = None) -> dict:
    raise RuntimeError("Acting author required; auxiliary memory generation is disabled")




def _fallback_compact(inputs: list[dict], *, continued: bool) -> dict:
    important = [x for x in inputs if int(x.get("salience") or 2) >= 3]
    sample = []
    for item in (important[:4] + inputs[:2] + inputs[-4:]):
        line = str(item.get("line") or item.get("text") or "").strip()
        if line and line not in sample:
            sample.append(line[:500])
    head = ("Сжатие моделью было недоступно; первичные события сохранены в JSONL. "
            "Ниже детерминированные опорные строки, не синтез.")
    if continued:
        head += " Эпизод продолжается через границу compact."
    return {"summary": head + ("\n" + "\n".join(f"- {x}" for x in sample) if sample else ""),
            "open_threads": [], "claims": [], "episodes": [], "degraded": True}


def _compact_dir(chat_id) -> Path:
    """Каталог компактов ИМЕННО этого ключа. Место здесь не подставляется сознательно:
    исторические компакты лежат под ключами веток, и читать их надо под их же ключом —
    иначе строгая привязка «компакт лежит там, где заявляет» перестала бы что-то
    значить. Сведение места делает `_member_keys`, а не подмена пути."""
    return COMPACTS_DIR / _safe(chat_id)


def _member_keys(chat_id) -> list[str]:
    """Ключи, чьи компакты составляют одно место. Всегда включает сам ключ и место.

    Два источника, и оба обязательны:
      * журнал свёрток (`places.json`) — НЕИЗМЕНЯЕМЫЙ. Он один отвечает за то, чтобы
        уже написанный компакт остался достижим, даже если реестр потом передумает.
        Отсюда же обратная сторона: спрашивая про ветку, доходим и до её места, иначе
        события, уже свёрнутые под местом, показались бы ветке горячими и свернулись
        бы второй раз (адверсарка 25.07, находка о двойном учёте);
      * реестр маршрутов — для ключей, о которых журнал ещё ничего не знает. Как только
        состояние места пересобирается, состав закрепляется в журнале (`rebuild_state`),
        и дальше реестр на этот набор уже не влияет.
    """
    key = str(chat_id)
    bound = bindings()
    keys = {key, place_key(key)}
    if bound.get(key):
        keys.add(str(bound[key]))
    keys.update(k for k, place in bound.items() if place in keys)
    for directory in (COMPACTS_DIR, EPISODES_DIR):
        if not directory.exists():
            continue
        try:
            for item in directory.iterdir():
                if item.is_dir() and item.name not in keys \
                        and place_key(item.name) in keys:
                    keys.add(item.name)
        except OSError:
            continue
    return sorted(keys)


def _episode_dir(chat_id) -> Path:
    return EPISODES_DIR / _safe(chat_id)


def _write_compact(chat_id, result: dict, *, tier: int, depth: int,
                   source_events: list[str], source_compacts: list[str], event_count: int,
                   continued: bool, legacy: bool = False, source_note: str = "",
                   first_ts: str = "", last_ts: str = "",
                   manifest: dict | None = None, staged_at: Path | None = None,
                   inherited_open_threads: str = "") -> dict:
    # ⚠ Манифест (seen/clipped) сознательно НЕ кладём в шапку компакта:
    # `_canonical_compact_graph` сверяет разобранную шапку с индексом провенанса на
    # СТРОГОЕ равенство словарей, и любой новый ключ выкидывает компакт из канона
    # целиком — то есть «улучшение провенанса» стёрло бы всю её сводку. Смысл фикса не
    # в шапке: `source_event_ids` теперь содержит ровно то, что модель видела, потому
    # что невлезшее вообще не сворачивается.
    del manifest
    created = time.time()
    cid = _id("cmp", created)
    all_sources = source_events + source_compacts
    meta = {
        "schema": "praxis.life.compact.v1", "id": cid, "chat_id": str(chat_id),
        "created_at": _utc_iso(created), "tier": int(tier), "depth": int(depth),
        "preservation_priority": min(memory_provenance.MAX_COMPACT_PRESERVATION_PRIORITY,
                                     round(1.0 + max(0, depth - 1) * 0.35, 3)),
        "source_event_ids": source_events, "source_compact_ids": source_compacts,
        "event_count": int(event_count), "continued": bool(continued),
        "legacy": bool(legacy), "degraded": bool(result.get("degraded")),
        "first_ts": first_ts, "last_ts": last_ts,
    }
    path = _compact_dir(chat_id) / f"{cid}.md"
    meta["path"] = path.relative_to(BASE).as_posix()
    parts = [f"<!-- praxis-compact: {json.dumps(meta, ensure_ascii=False, separators=(',', ':'))} -->",
             f"# Compact {cid}", "", f"_Tier {tier} · depth {depth} · "
             f"источников {len(all_sources)} · событий {event_count}"
             f"{' · эпизод продолжается' if continued else ''}_", "", "## Суть",
             str(result.get("summary") or "").strip()]
    if source_note:
        parts += ["", "## Ограничение происхождения", source_note.strip()]
    threads = [str(x).strip() for x in (result.get("open_threads") or []) if str(x).strip()]
    if inherited_open_threads:
        # This is the verified predecessor's section body, not a list of new
        # threads. Copy it without re-bulleting or normalizing its whitespace.
        parts += ["", "## Открытые нити", inherited_open_threads]
    elif threads:
        parts += ["", "## Открытые нити"] + [f"- {x}" for x in threads]
    claims = [x for x in (result.get("claims") or []) if isinstance(x, dict)]
    if claims:
        parts += ["", "## Claim-кандидаты (не канон до ReflectionRun)"]
        for c in claims:
            refs = [str(x) for x in (c.get("evidence_ids") or []) if str(x) in all_sources]
            parts.append(f"- **{str(c.get('subject') or '—').strip()}**: "
                         f"{str(c.get('text') or '').strip()} "
                         f"_(confidence: {c.get('confidence') or 'uncertain'}; evidence: "
                         f"{', '.join(refs) or 'нет'})_")
    parts += ["", "## Происхождение"]
    if source_events:
        parts.append("- Events: " + ", ".join(source_events))
    if source_compacts:
        parts.append("- Compacts: " + ", ".join(source_compacts))
    rendered = "\n".join(parts).rstrip() + "\n"
    if staged_at is not None:
        staged_at.write_bytes(rendered.encode("utf-8"))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".md.tmp")
        tmp.write_bytes(rendered.encode("utf-8"))
        if forks_runtime.active() is not None:
            forks_runtime.active().invalidate()
        tmp.replace(path)
    return meta


def read_artifact_meta(path: Path) -> dict:
    try:
        first = path.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
    except (OSError, IndexError):
        return {}
    m = _META_RE.match(first.strip())
    if not m:
        return {}
    try:
        return json.loads(m.group(2))
    except Exception:
        return {}


def _compact_section(text: str, title: str) -> str:
    match = re.search(rf"^## {re.escape(title)}[ \t]*\r?$\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return (match.group(1) if match else "").strip("\r\n")



def _compact_recap(text: str) -> str:
    """Extract only the writer-owned recap section, never a whole malformed file."""
    return _compact_section(text, "Суть").strip()


def _read_compact_candidate(path: Path, chat_id: str | int, *, full_text: bool = False,
                            staged_at: Path | None = None) -> tuple[dict, str]:
    """Bind a compact to its canonical chat path and exact v1 writer schema."""
    expected_chat = str(chat_id)
    try:
        target = path.resolve()
        expected_dir = _compact_dir(expected_chat).resolve()
        if target.parent != expected_dir:
            return {}, ""
        # A recap with CRLF must survive both staged readback and the next
        # rolling selection byte-for-byte. Keep the old bare-CR section boundary.
        with (staged_at or target).open(encoding="utf-8", newline="") as handle:
            text = handle.read()
        if not full_text and '\r' in text:
            text = re.sub(r'\r(?!\n)', '\n', text)
        relative = target.relative_to(BASE.resolve()).as_posix()
    except (OSError, UnicodeError, ValueError):
        return {}, ""
    if not text or len(text) > 2_000_000:
        return {}, ""
    lines = text.splitlines()
    match = _META_RE.fullmatch(lines[0].strip()) if lines else None
    if not match or match.group(1) != "compact":
        return {}, ""
    try:
        meta = json.loads(match.group(2))
    except (TypeError, ValueError):
        return {}, ""
    if not isinstance(meta, dict) or set(meta) != _COMPACT_KEYS:
        return {}, ""
    compact_id = meta.get("id")
    string_keys = ("schema", "id", "chat_id", "created_at", "first_ts", "last_ts", "path")
    if (any(type(meta.get(key)) is not str for key in string_keys)
            or any(type(meta.get(key)) is not int for key in ("tier", "depth", "event_count"))
            or type(meta.get("preservation_priority")) not in (int, float)
            or any(type(meta.get(key)) is not bool for key in ("continued", "legacy", "degraded"))
            or type(meta.get("source_event_ids")) is not list
            or type(meta.get("source_compact_ids")) is not list):
        return {}, ""
    event_ids = meta["source_event_ids"]
    compact_ids = meta["source_compact_ids"]
    if (meta["schema"] != "praxis.life.compact.v1"
            or meta["chat_id"] != expected_chat
            or not _COMPACT_ID_RE.fullmatch(compact_id)
            or target.stem != compact_id
            or meta["path"] != relative
            or not _UTC_MILLIS_RE.fullmatch(meta["created_at"])
            or meta["tier"] < 1 or meta["depth"] < 1 or meta["event_count"] < 0
            or meta["preservation_priority"] <= 0
            or any(type(value) is not str or not _EVENT_ID_RE.fullmatch(value) for value in event_ids)
            or any(type(value) is not str or not _COMPACT_ID_RE.fullmatch(value) for value in compact_ids)
            or len(event_ids) != len(set(event_ids))
            or len(compact_ids) != len(set(compact_ids))):
        return {}, ""
    legacy = meta["legacy"]
    if legacy:
        if event_ids or compact_ids or meta["event_count"] != 0:
            return {}, ""
    elif (not _UTC_MILLIS_RE.fullmatch(meta["first_ts"])
          or not _UTC_MILLIS_RE.fullmatch(meta["last_ts"])):
        return {}, ""
    elif event_ids and compact_ids:
        if meta["event_count"] <= len(event_ids):
            return {}, ""
    elif event_ids:
        if meta["tier"] != 1 or meta["depth"] != 1 or meta["event_count"] != len(event_ids):
            return {}, ""
    elif compact_ids:
        if meta["tier"] < 2 or meta["depth"] < 2 or meta["event_count"] < 1:
            return {}, ""
    else:
        return {}, ""
    recap = _compact_recap(text)
    if not recap or f"# Compact {compact_id}" not in text:
        return {}, ""
    return meta, text if full_text else recap


def _compact_candidates(compact_id: str, chat_id: str | int | None = None, *,
                        full_text: bool = False) -> list[tuple[dict, str]]:
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        row = forks_inspect.read(store, compact_id, chat_id)
        if not row:
            return []
        meta, text, _, _ = row
        return [(meta, text if full_text else _compact_recap(text))]
    if not _COMPACT_ID_RE.fullmatch(str(compact_id or "")) or not COMPACTS_DIR.exists():
        return []
    # Компакт одного места мог быть записан под ключом ветки — ищем по всем ключам
    # места, но каждый кандидат по-прежнему привязывается к СВОЕМУ каталогу.
    members = _member_keys(chat_id) if chat_id is not None else []
    paths = ([_compact_dir(member) / f"{compact_id}.md" for member in members]
             if chat_id is not None else list(COMPACTS_DIR.glob(f"*/{compact_id}.md")))
    out: list[tuple[dict, str]] = []
    for path in paths:
        if chat_id is not None:
            bound_chat = path.parent.name
        else:
            declared = read_artifact_meta(path).get("chat_id")
            if type(declared) is not str:
                continue
            bound_chat = declared
        item = (_read_compact_candidate(path, bound_chat, full_text=True) if full_text
                else _read_compact_candidate(path, bound_chat))
        if item[0]:
            out.append(item)
    return out


def compact_meta(compact_id: str, chat_id: str | int | None = None) -> dict:
    candidates = _compact_candidates(compact_id, chat_id)
    return dict(candidates[0][0]) if len(candidates) == 1 else {}


def compact_text(compact_id: str, chat_id: str | int | None = None) -> str:
    candidates = _compact_candidates(compact_id, chat_id)
    return candidates[0][1] if len(candidates) == 1 else ""


def _episode_groups(inputs: list[dict]) -> list[list[dict]]:
    if not inputs:
        return []
    groups, cur = [], [inputs[0]]
    for prev, item in zip(inputs, inputs[1:]):
        gap = _epoch(item.get("ts")) - _epoch(prev.get("ts"))
        if gap >= EPISODE_GAP_SEC:
            groups.append(cur)
            cur = [item]
        else:
            cur.append(item)
    groups.append(cur)
    return groups


def _write_episodes(chat_id, compact_id: str, inputs: list[dict], proposed: list[dict],
                    continued: bool) -> list[str]:
    by_id = {str(x.get("id")): i for i, x in enumerate(inputs)}
    ranges = []
    for ep in proposed or []:
        if not isinstance(ep, dict):
            continue
        a, b = str(ep.get("start_id") or ""), str(ep.get("end_id") or "")
        if a in by_id and b in by_id and by_id[a] <= by_id[b]:
            ranges.append((by_id[a], by_id[b], ep))
    ranges.sort(key=lambda item: (item[0], item[1]))
    # A model may return only the interesting episode and silently omit the rest.
    # Episode artifacts are provenance, so accept a proposal only when it covers
    # the folded prefix exactly once, without gaps or overlaps.
    cursor = 0
    complete = bool(ranges)
    for start, end, _ in ranges:
        if start != cursor:
            complete = False
            break
        cursor = end + 1
    complete = complete and cursor == len(inputs)
    specs = [(inputs[start:end + 1], ep) for start, end, ep in ranges] if complete else []
    if not specs:
        groups = _episode_groups(inputs)
        specs = [(g, {"title": "Эпизод диалога", "summary": "",
                      "status": "continued" if continued and i == len(groups) - 1 else "closed"})
                 for i, g in enumerate(groups)]
    made = []
    for group, ep in specs:
        if not group:
            continue
        eid = _id("ep")
        status = str(ep.get("status") or "closed")
        if continued and group[-1].get("id") == inputs[-1].get("id"):
            status = "continued"
        meta = {"schema": "praxis.life.episode.v1", "id": eid, "chat_id": str(chat_id),
                "created_at": _utc_iso(), "status": status, "compact_id": compact_id,
                "source_event_ids": [str(x.get("id")) for x in group],
                "first_ts": group[0].get("ts"), "last_ts": group[-1].get("ts")}
        path = _episode_dir(chat_id) / f"{eid}.md"
        meta["path"] = path.relative_to(BASE).as_posix()
        summary = str(ep.get("summary") or "").strip()
        if not summary:
            summary = "\n".join(f"- {str(x.get('line') or x.get('text') or '')[:500]}" for x in group)
        body = (f"<!-- praxis-episode: {json.dumps(meta, ensure_ascii=False, separators=(',', ':'))} -->\n"
                f"# {str(ep.get('title') or 'Эпизод диалога').strip()}\n\n"
                f"_Статус: {status}; compact: {compact_id}_\n\n{summary}\n\n"
                f"## Events\n- " + "\n- ".join(meta["source_event_ids"]) + "\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        store = forks_runtime.active()
        if store is None:
            path.write_text(body, encoding="utf-8")
        else:
            import forks_inspect
            forks_inspect.episode(store, path, body)
        made.append(eid)
    return made


def tape_window(rows: list[dict], max_chars: int | None = None) -> list[dict]:
    """Самые свежие записи ленты, умещающиеся в max_chars знаков (по полю `line`).

    Последняя запись едет всегда, даже если она одна длиннее потолка: то, на что
    она отвечает, из кадра не выпадает. 0 — без потолка (как было).
    """
    limit = TAPE_CHARS if max_chars is None else int(max_chars)
    if limit <= 0 or not rows:
        return list(rows)
    kept: list[dict] = []
    used = 0
    for row in reversed(rows):
        cost = len(str(row.get("line") or "")) + 1
        if kept and used + cost > limit:
            break
        kept.append(row)
        used += cost
    kept.reverse()
    return kept


def plan_hot_fold(hot: list[dict], *, force: bool = False, tape_chars: int | None = None,
                  place: str | int | None = None, physical_pressure: dict | None = None,
                  target_keep: int | None = None) -> dict:
    """`tape_chars` — потолок ленты в знаках для ЭТОГО места (13.09: группе свой рычаг);
    None — общий TAPE_CHARS, 0 — давления по знакам нет. `place` — чьё окно: комнате
    свои пороги (`hot_bounds`, 25.09), без места — прежние HOT_*.
    physical_pressure includes retained rows that cannot become fold sources.
    target_keep overrides the count target for an accepted offer, not the
    current pressure thresholds or the existing token/character safety rules.
    """
    tape_limit = TAPE_CHARS if tape_chars is None else max(0, int(tape_chars))
    lo, hi, hard_hi, token_cap = hot_bounds(place)
    if target_keep is not None:
        lo = target_keep
    selectable = len(hot)
    token_rows = [int(x.get("tokens") or estimate_tokens(x.get("line", ""))) for x in hot]
    count = physical_pressure["count"] if physical_pressure else selectable
    tokens = physical_pressure["tokens"] if physical_pressure else sum(token_rows)
    chars = (physical_pressure["chars"] if physical_pressure else
             sum(len(str(x.get("line") or "")) for x in hot))
    if selectable < 2:
        return {"due": False, "reason": "too_short", "count": count, "tokens": tokens,
                "chars": chars}
    # Издание 03.12.2026: предел, который несвёртываемые строки держат сами
    # (`_fold_pressure` → `unrelievable`), план не преследует — свёртка его не снимет.
    closed = set((physical_pressure or {}).get("unrelievable") or ())
    char_pressure = tape_limit > 0 and chars > tape_limit and "tape_chars" not in closed
    pressure = (count >= hi or (tokens > token_cap and "token_cap" not in closed)
                or char_pressure or force)
    if not pressure:
        return {"due": False, "reason": "within_window", "count": count, "tokens": tokens,
                "chars": chars}
    token_pressure = tokens > token_cap and "token_cap" not in closed
    token_target = 1
    if token_pressure:
        suffix_tokens = tokens
        for i in range(1, selectable):
            suffix_tokens -= token_rows[i - 1]
            token_target = i
            if suffix_tokens <= token_cap:
                break
    if char_pressure:
        # Лента переросла потолок в знаках: сворачиваем старое так, чтобы горячим
        # осталось ~TAPE_KEEP потолка. Давление жёсткое, как у токенов: ждать границу
        # эпизода нельзя — кадр уже превышен.
        keep = int(tape_limit * TAPE_KEEP)
        suffix_chars = chars
        char_target = 1
        for i in range(1, selectable):
            suffix_chars -= len(str(hot[i - 1].get("line") or ""))
            char_target = i
            if suffix_chars <= keep:
                break
        token_pressure = True
        token_target = max(token_target, char_target)
    count_target = max(1, count - lo) if count >= hi or force else 1
    # ПОТОЛОК ПЛАНА — сколько влезает в один промпт. Замер 21.08 по AbstractDL:
    # кольцо 3802 при потолке 125, план просил свернуть 3752 события разом, модель
    # брала префикс на 48 000 знаков, остальное честно объявлялось невлезшим — и
    # следующий проход планировал те же 3752. Сорок три вызова модели в сутки, ноль
    # срезанных событий. Теперь план и упаковка меряют одним и тем же.
    budget_fit = budget_prefix(hot)
    target = min(max(count_target, token_target), budget_fit)
    min_remaining = 1 if token_pressure or force else lo
    candidates = []
    for i in range(1, selectable):
        remaining = count - i
        if i > budget_fit:
            break
        if remaining < min_remaining or (token_pressure and i < token_target):
            continue
        gap = _epoch(hot[i].get("ts")) - _epoch(hot[i - 1].get("ts"))
        if gap >= EPISODE_GAP_SEC:
            candidates.append((abs(i - target), i, gap))
    if candidates:
        _, fold, gap = min(candidates)
        return {"due": True, "fold": fold, "continued": False, "reason": "episode_boundary",
                "gap_sec": gap, "count": count, "tokens": tokens,
                "budget_fit": budget_fit,
                # 25.09: жёсткий ли повод (токены/знаки/HARD_HI/force) — мягкий только предлагается
                "hard": bool(token_pressure or char_pressure or count >= hard_hi or force)}
    hard = token_pressure or count >= hard_hi or force
    if not hard:
        return {"due": False, "reason": "open_episode", "count": count, "tokens": tokens}
    valid = [i for i in range(1, selectable)
             if count - i >= min_remaining and (not token_pressure or i >= token_target)
             and i <= budget_fit
             and str(hot[i - 1].get("direction")) == "out"]
    fold = min(valid, key=lambda i: abs(i - target)) if valid else max(1, min(target, selectable - 1))
    # Прогресс обязан быть монотонным: свернуть меньше одной записи нельзя, больше
    # влезающего — бессмысленно. Между этими двумя границами план всегда исполним.
    fold = max(1, min(fold, budget_fit))
    return {"due": True, "fold": fold, "continued": True, "hard": True,
            "reason": ("token_cap" if tokens > token_cap else
                       "tape_chars" if char_pressure else "hard_window"),
            "count": count, "tokens": tokens, "chars": chars, "budget_fit": budget_fit}


def _frontier_input(meta: dict, chat_id: str | int) -> dict:
    return {"id": meta.get("id"), "text": compact_text(str(meta.get("id") or ""), chat_id),
            "salience": 3 if meta.get("continued") else 2,
            "preservation_priority": meta.get("preservation_priority") or 1.0,
            "ts": meta.get("created_at")}


def _fold_tiers(chat_id, state: dict) -> list[str]:
    return []


def _drop_unprovable_inputs(inputs: list[dict], chat_id) -> list[dict]:
    """Убрать из свёртки строки, которых не видит индекс доказательств.

    В кольце и в ленте они остаются: сказанное не исчезает из разговора. Но свёртка,
    назвавшая такое событие источником, не разрешается НИКОГДА — и её же источники
    остаются непокрытыми, то есть следующий проход свернёт тот же блок заново. Ровно
    так стояло кольцо комнаты Ouroboros: три строки на 152 события (21.09).
    """
    kept = [row for row in inputs if not row.get("unprovable")]
    if len(kept) != len(inputs):
        names = [str(row.get("id")) for row in inputs if row.get("unprovable")]
        # Громко об этом говорит пересборка состояния, по разу на место; здесь было бы
        # по разу на КАЖДУЮ попытку свёртки.
        log.debug("свёртка места %s: %d событий не идут в свёртку (индекс их не "
                  "принимает), остаются горячими: %s",
                  chat_id, len(names), ", ".join(names[:3]))
    return kept


def _current_fold_inputs(rows: list[dict], chat, *, evidence=None) -> list[dict]:
    """Plan a hot fold against the same peer-wide revisions as publication.

    A Telegram delete can be observed first at the root and again in a separate
    topic. Both are current in their own place, only one is current for the peer.
    Leave raw, hot and coverage ledgers intact. Never import another place's row
    or silently discard unknown evidence. Strict readback still proves every ID.
    """
    eligible = _drop_unprovable_inputs(rows, chat)
    if not eligible:
        return eligible
    if evidence is None:
        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
    current = evidence["current_event_ids"]
    events = evidence["events"]
    result = []
    for item in eligible:
        eid = str(item.get("id"))
        if eid not in current:
            event = events.get(eid)
            if event is not None and memory_provenance.telegram_message_key(event) is not None:
                continue
        result.append(item)
    return result


def _compact_provable(compact_id: str) -> bool:
    """Принимает ли собственный провенанс только что написанную свёртку.

    Молчащий прибор приговором не считается: не сумели спросить — верим записи.
    """
    try:
        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
        return bool(memory_provenance.compact_coverage(
            str(compact_id), evidence).get("valid"))
    except Exception:
        log.warning("проверка свежей свёртки %s не удалась", compact_id, exc_info=True)
        return True


def _discard_unprovable_compact(meta: dict, where: str) -> bool:
    """Снести свёртку, которую её собственное разрешение не принимает. True — снесли.

    ОБЩАЯ ОГРАДА, поставленная 21.09 после трёх мельниц подряд. У всех трёх форма
    одна: свёртка написана, разрешение её не приняло, источники остались там же,
    и следующий проход написал её заново — вызов модели в минуту без движения
    памяти. Причины были разные (недоказуемое событие, пересечение детей, границы
    не по min/max), и будут ещё; здесь закрыта не причина, а СПОСОБ, которым любая
    такая причина превращается в бесконечный цикл.

    Свежую свёртку можно удалять: на неё ещё никто не сослался — ни состояние, ни
    событие `memory_compact`, ни расписка. Оставить её значит оставить и мельницу.
    """
    compact_id = str(meta.get("id") or "")
    if not compact_id or _compact_provable(compact_id):
        return False
    log.error("%s: свежая свёртка %s не принимается собственным разрешением — сношу "
              "и НЕ считаю её источники свёрнутыми (иначе они мелются по кругу)",
              where, compact_id)
    path = meta.get("path")
    if path:
        try:
            (BASE / str(path)).unlink(missing_ok=True)
        except (OSError, ValueError):
            log.warning("не смог убрать файл негодной свёртки %s", path, exc_info=True)
    return True


def _tier_fold_own_leaves(meta: dict) -> frozenset[str] | None:
    """События свёртки, если они видны из её собственной шапки; иначе None.

    A rolling compact may have its own events AND earlier leaves via a predecessor,
    even in tier 1. In that case only full resolution can prove disjointness.
    """
    if meta.get("source_compact_ids"):
        return None
    return frozenset(str(x) for x in (meta.get('source_event_ids') or ()))


def _tier_fold_leaves(meta: dict, evidence_ref: list) -> frozenset[str] | None:
    """Листья свёртки любого яруса — для проверки, что дети не делят события.

    25.09, диагноз по проду (AbstractDL: 64 общих события у детей яруса 3, Ouroboros: 4
    у яруса 2). Пересечение проверялось только у первого яруса; выше кандидат брался с
    делящими листья детьми, родитель писался, разрешение отвергало его
    (`len(unique_leaves) != len(leaves)`), и ярус сворачивал ту же пачку снова и снова —
    пять раз в день, а верхний ярус этих комнат не рос никогда. Индекс доказательств
    кэширован по подписям файлов и разрешения мемоизированы, поэтому подъём листьев
    здесь стоит стата, а не полного чтения графа. Индекс строится один раз на выбор
    кандидата и передаётся через `evidence_ref` (список из одного элемента или пустой).
    """
    own = _tier_fold_own_leaves(meta)
    if own is not None:
        return own
    compact_id = str(meta.get("id") or "")
    if not compact_id:
        return None
    try:
        if not evidence_ref:
            evidence_ref.append(memory_provenance.claim_evidence_index(MEM_DIR))
        resolved = memory_provenance.compact_coverage(compact_id, evidence_ref[0])
    except Exception:
        log.warning("листья свёртки %s не поднялись — пересечение не проверено",
                    compact_id, exc_info=True)
        return None
    if not resolved.get("valid"):
        return None
    return frozenset(str(x) for x in (resolved.get("leaves") or ()))


def _tier_fold_bounds(sources: list[dict]) -> tuple[str, str]:
    """Границы родителя — min/max по детям, а НЕ края списка.

    Разрешение свёртки (`memory_provenance._resolve_compact`) считает `first_ts` и
    `last_ts` именно так. Пока место было одной лентой, края отсортированного списка
    совпадали с min/max; у места из нескольких веток дети идут внахлёст по времени, и
    родитель с краями списка не принимается собственным разрешением — навсегда.
    """
    first = [str(x.get("first_ts") or "") for x in sources if x.get("first_ts")]
    last = [str(x.get("last_ts") or "") for x in sources if x.get("last_ts")]
    return (min(first, default=""), max(last, default=""))


def _tier_fold_candidate(chat_id: str | int, state: dict) -> dict | None:
    """Describe the next higher-tier fold without writing or calling the model."""
    tier = 1
    for _ in range(16):
        same = sorted(
            [x for x in state.get("frontier", []) if int(x.get("tier") or 1) == tier],
            key=lambda x: (
                _epoch(x.get("first_ts")) or _epoch(x.get("created_at")),
                x.get("id", ""),
            ),
        )
        if len(same) >= TIER_HI:
            count = min(len(same), max(1, TIER_HI - TIER_LO))
            # Дети не смеют делить событие. Разрешение свёртки запрещает повтор листа
            # целиком: родитель над пересекающимися детьми невалиден НАВСЕГДА, его
            # источники остаются во фронтире, и ярус сворачивает их снова и снова — по
            # вызову модели в минуту (замер 21.09, комната Ouroboros: 23 таких родителя
            # подряд). Пересечение настоящее: ветки места сводились каждая под своим
            # ключом, а потом ключи привязались к одному месту.
            sources: list[dict] = []
            seen_leaves: set[str] = set()
            skipped: list[str] = []
            unresolved: list[str] = []
            evidence_ref: list = []
            for item in same:
                leaves = _tier_fold_leaves(item, evidence_ref)
                if leaves is None:
                    # 25.09 (ревью V4 N1): покрытие ребёнка не разрешилось — листьев не
                    # знаем, и родитель над ним будет отвергнут разрешением: та же
                    # мельница другим путём. Не берём; ребёнок ждёт refresh.
                    unresolved.append(str(item.get("id")))
                    continue
                if leaves and (leaves & seen_leaves):
                    skipped.append(str(item.get("id")))
                    continue
                sources.append(item)
                if leaves:
                    seen_leaves |= leaves
                if len(sources) >= count:
                    break
            if skipped:
                log.warning(
                    "свёртка яруса %d: %d источник(ов) делят события с уже взятыми, "
                    "беру без них (%s)", tier, len(skipped), ", ".join(skipped[:5]))
            if unresolved:
                log.warning(
                    "свёртка яруса %d: %d источник(ов) с неразрешённым покрытием — не беру "
                    "(%s)", tier, len(unresolved), ", ".join(unresolved[:5]))
            if len(sources) >= 2:
                continued = any(bool(x.get("continued")) for x in sources)
                return {
                    "tier": tier,
                    "sources": sources,
                    "source_ids": [str(x.get("id")) for x in sources],
                    "inputs": [_frontier_input(x, chat_id) for x in sources],
                    "continued": continued,
                    "depth": max(int(x.get("depth") or tier) for x in sources) + 1,
                }
        if not any(int(x.get("tier") or 1) > tier for x in state.get("frontier", [])):
            return None
        tier += 1
    return None


def _fold_tiers_transactional(chat_id: str | int) -> list[str]:
    """Fold warm tiers with evaluator work outside the derived-state transaction.

    25.08: имена fallback-родителей возвращаются ВТОРЫМ списком. Раньше
    деградация верхних ярусов записывалась в meta и событие memory_compact,
    но не всплывала в возврат — стоп-кран compact_places видел только
    degraded первого яруса, и обрыв модели посреди каскада молча клал
    механическую выжимку в вершину пирамиды (живой пример: 0fcb8b61).
    """
    return [], []


def _subtree_event_rows(evidence: dict, compact_id: str, _seen: set | None = None) -> list[dict]:
    """Все исходные события под свёрткой, сквозь ярусы (для имён авторов окна)."""
    seen = _seen if _seen is not None else set()
    if compact_id in seen:
        return []
    seen.add(compact_id)
    meta = (evidence.get("compacts") or {}).get(compact_id) or {}
    events = evidence.get("events") or {}
    rows = [row for row in (events.get(str(e)) for e in (meta.get("source_event_ids") or []))
            if isinstance(row, dict)]
    for child in meta.get("source_compact_ids") or []:
        rows += _subtree_event_rows(evidence, str(child), seen)
    return rows


def reissue_degraded_compact(chat_id: str | int, compact_id: str, *,
                             why: str = "degraded") -> dict:
    """Перевыпустить обрубок: та же пачка событий, но сводка от модели.

    24.09: второй законный повод — `why="foreign_self"`: сводка назвала «я» другого
    автора своего же окна («Я — Hope»). Проверяется по файлу, а не по слову вызывающего;
    остальные предохранители (лист, без родителя, источники на месте) те же.

    Обрубок — свёртка, написанная `_fallback_compact` без модели: механическая
    выжимка вместо синтеза. К 21.09 их 688 из 5000, почти все — от потолка
    `COMPACT_MAX_TOKENS = 4000`, который держался до `98b6bc71`.

    ⛔ ТОЛЬКО ЛИСТ БЕЗ РОДИТЕЛЯ. Если обрубок уже свёрнут выше, удалять его нельзя:
    родитель останется с висящей ссылкой, разрешение его не примет, и ярус начнёт
    писать его заново — ровно та мельница, которую чинили 21.09. Поэтому родители
    ищутся по всему индексу, а не по состоянию места.

    Порядок: модель → новая свёртка → проверка её собственным разрешением → и только
    потом снос старой. Модель молчит или новая не принята — старая остаётся на месте:
    обрубок хуже синтеза, но лучше дыры.

    Эпизоды старой свёртки не переписываются: они описывают те же события и остаются
    честными; ссылка на снесённый компакт в них — история, а не факт о настоящем.
    """
    return {"ok": False, "reason": "acting_author_required"}


def _complete_authored_fold_request(chat: str, compact_id: str, folded: int, hot: int) -> None:
    """Close a fold request the window left waiting for THIS room, if one is waiting.

    Edition legacy. The window's fold button has refused for a long time
    (`deskd/control.py`: the author writes the recap), so in a fresh installation
    nothing waits here and this function does nothing. An older installation may
    still hold `memory/.state/fold-receipt.json` for a room; its next authored fold
    closes that receipt as done. Kept for that case only.
    """
    control_receipt = MEM_DIR / ".state" / "fold-receipt.json"
    previous = {}
    try:
        previous = json.loads(control_receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if isinstance(previous, dict) and previous.get("room") == chat and previous.get("state") in ("requested", "running"):
        receipt = {**previous, "state": "done", "compact_id": compact_id,
                   "folded": folded, "hot": hot, "at": _utc_iso(),
                   "note": "Авторская выжимка записана и прочитана обратно; исходники сохранены."}
        try:
            _atomic_json(control_receipt, receipt)
        except OSError:
            log.warning('could not close legacy fold receipt for %s', chat, exc_info=True)


def _plan_authored_hot(rows: list[dict], pressure: dict, place: str, *,
                       force: bool = False, target_keep: int | None = None) -> dict:
    """Plan against the physical hot set, including legally unselectable residuals.

    The planner also learns which limits no fold can hold (`pressure["unrelievable"]`,
    edition 03.12.2026): it does not chase them.
    """
    options = ({"physical_pressure": pressure}
               if pressure["count"] != len(rows) or pressure.get("unrelievable") else {})
    if target_keep is not None:
        options["target_keep"] = target_keep
    plan = plan_hot_fold(rows, force=force, tape_chars=pressure["tape_chars"], place=place, **options)
    # Edition tapes can be backed by either desktop rows or Telegram life
    # events. Offer the author an early batch without granting a model call or
    # marking any source covered. The exact inputs are re-read at prepare/apply.
    if (not force and not pressure["hard"] and not plan.get("due")
            and len(rows) >= 2 and fold_offer_enabled()
            and os.getenv("PRAXIS_EPOCH_ARCHIVE_EARLY", "1") == "1"):
        near = [metric for metric, key in (("chars", "tape_chars"), ("tokens", "token_cap"))
                if pressure.get(key, 0) > 0 and key not in pressure.get("unrelievable", ())
                and 4 * pressure[key] <= 5 * pressure[metric] <= 5 * pressure[key]]
        if near:
            early = plan_hot_fold(rows, force=True, tape_chars=pressure["tape_chars"], place=place, **options)
            if early.get("fold"):
                return {**early, "hard": False, "reason": "early_capacity", "metrics": near}
    if pressure["hard"] and not plan.get("fold"):
        return {**plan, "reason": "hard_hot_no_selectable_prefix", "hard": True}
    return plan


def offer_refresh_if_due(store, place):
    """Keep the cheap negative; serialize the final decision with author commits."""
    import forks_inspect
    if store.stale_candidate(place):
        with _state_write_guard(place), forks_inspect.cut(store, place) as resolved:
            if forks_inspect.has_debt(store.db, resolved):
                compact_if_due(resolved, force=True)


def compact_if_due(chat_id: str | int, *, force: bool = False) -> dict:
    """Publish a current acting-author offer; never generate or advance coverage.

    Hot and higher-tier pressure share the offer. Force/night/hard pressure changes
    urgency, not authorship. prepare/apply binds the author's text to exact sources.

    Edition (03.12.2026, port of the live Praxis memory-headroom work): the offer
    measures the whole physical hot ring — residual rows included — and carries typed
    pressure, so the frame can say why it is urgent. One limit of the edition: a pressure
    no fold can relieve is not offered (`_fold_pressure`, `unrelievable`). The edition's
    write lock and its locked state rebuild stay: callers may race inside one desktop
    process.
    """
    chat_id = adopt_place(chat_id)
    with _state_write_guard(chat_id), _writer_guard():
        store = forks_runtime.active()
        if store is None:
            state = _rebuild_state_locked(chat_id)
            physical = list(state.get('hot') or [])
            tiers: dict[int, int] = {}
            for item in state.get('frontier') or []:
                tier = int(item.get('tier') or 1)
                tiers[tier] = tiers.get(tier, 0) + 1
            tier_due = any(count >= TIER_HI for count in tiers.values())
        else:
            physical, tier_due = store.offer_state(chat_id)
        rows = _drop_unprovable_inputs(physical, chat_id)
        # Counts may over-offer stale/overlapping children. Only the author's exact
        # prepare path resolves leaves/bodies; this notification advances no coverage.
        pressure = _fold_pressure(physical, place=chat_id, tape_chars=tape_chars_for(chat_id),
                                  tier_due=tier_due, force=force)
        plan = _plan_authored_hot(rows, pressure, chat_id, force=force)
        due = bool(plan.get("due") or pressure["hard"] or tier_due or force
                   or pressure["count"] >= pressure["hi"])
        if due:
            saved = bool(_note_fold_offer(
                chat_id, {**plan, "count": pressure["count"], "tokens": pressure["tokens"]},
                hard=bool(plan.get("hard")), pressure=pressure))
        else:
            try:
                _remove_fold_offer(chat_id)
                saved = True
            except FoldOffersUnavailable:
                log.warning('could not reconcile fold offers for %s', chat_id, exc_info=True)
                saved = False
        return {"ok": saved, "folded": 0, "hot": len(physical),
                "offered": due and saved, "offer_due": due,
                **({"reason": "fold_offers_unavailable"} if not saved else {}),
                "author_required": True, "plan": plan, "tiers": [], "degraded_tiers": []}




def _compact_once(chat_id: str | int, *, force: bool = False) -> dict:
    """Compatibility entry: publish an acting-author offer, with no generation."""
    return compact_if_due(chat_id, force=force)


# Разбор свёрток места: пофайловый кэш по отпечатку жизни.
#
# Свёртка неизменяема по построению — `_write_compact` кладёт файл один раз и больше его
# не трогает. Но `_parse_place_compacts` перечитывал и перепроверял ВСЕ файлы места заново
# на каждый вызов, а вызывается он из обоих графов, то есть из каждой сборки кадра.
#
# Замер 16.09 в боевом контейнере, место `<private-root-room>` (2080 файлов, 13 МБ):
#     вызов целиком                         1,25 с
#       из них чтение байтов                0,16 с
#       отпечаток (stat + sha хвоста)       0,12 с
#       разбор шапки                        0,13 с
#       выделение recap                     0,26 с
#       остальное — проверки схемы и привязки
# Стадия кадра `old_context.summary` платила это КАЖДЫЙ ход: на живом ходе она стоила
# 3,6–3,9 с, из них 1,2–1,5 с — вот этот перечитанный разбор.
#
# Ключ кэша — `memory_provenance._life_file_signature` (путь, размер, mtime_ns, инода и
# sha256 хвоста). Тот же самый, которым индекс доказательств решает, перечитывать ли файл:
# одно понятие «файл изменился» на всё дерево, а не второе своё. Отпечаток считается
# ВСЕГДА — кэш экономит разбор и проверки, но не право не смотреть на диск. Слепое пятно
# отпечатка названо в самой `_life_file_signature` и здесь не расширяется.
#
# ⚠ Цена вслух: кэш держит и тело recap — около 20 МБ на все места, из них 13 МБ Абстракт.
# Рядом с 3,4 ГБ, которые контейнер занимает и без него, это 0,6 %. Станет дорого — тела
# читаются по требованию: шапки нужны всем, тело recap — только `context_summary`.
#
# ⚠ Наружу отдаются КОПИИ: прежний разбор возвращал свежие объекты на каждый вызов, и
# `rebuild_state` кладёт эти же шапки в состояние места. Кэш, отдающий свой собственный
# словарь, однажды получил бы правку снаружи и молча раздавал бы её дальше.
_COMPACT_PARSE_CACHE: dict[str, tuple[tuple, tuple[dict, str]]] = {}
_COMPACT_PARSE_LOCK = threading.Lock()


def _copy_compact_parse(item: tuple[dict, str]) -> tuple[dict, str]:
    """Свежие объекты на каждый вызов — как их отдавал разбор с диска."""
    meta, recap = item
    if not meta:
        return {}, recap
    fresh = dict(meta)
    fresh["source_event_ids"] = list(meta["source_event_ids"])
    fresh["source_compact_ids"] = list(meta["source_compact_ids"])
    return fresh, recap


def _parse_place_compacts(chat_id: str | int, *, members=None) -> tuple[dict[str, tuple[dict, str]], bool]:
    """Прочитать с диска все компакты места. Самая дорогая половина — и общая для
    обоих графов, поэтому она отдельно: разбор один, фильтров два.

    Разбор каждого файла запоминается по его отпечатку (`_COMPACT_PARSE_CACHE`): свёртки
    неизменяемы, а перечитывались на каждый ход. Отказ файла запоминается тоже — иначе
    битый файл проверялся бы заново каждый раз именно потому, что он битый.
    """
    expected_chat = str(chat_id)
    parsed: dict[str, tuple[dict, str]] = {}
    legacy_seen = False
    walked: list[str] = []
    seen: set[str] = set()
    for member in (_member_keys(expected_chat) if members is None else members):
        cdir = _compact_dir(member)
        if not cdir.exists():
            continue
        walked.append(cdir.as_posix() + "/")
        for path in sorted(cdir.glob("*.md")):
            key = path.as_posix()
            seen.add(key)
            signature = memory_provenance._life_file_signature(path)
            item = None
            if signature is not None:
                with _COMPACT_PARSE_LOCK:
                    hit = _COMPACT_PARSE_CACHE.get(key)
                if hit is not None and hit[0] == signature:
                    item = _copy_compact_parse(hit[1])
            if item is None:
                item = _read_compact_candidate(path, member)
                if signature is not None:
                    with _COMPACT_PARSE_LOCK:
                        _COMPACT_PARSE_CACHE[key] = (signature, _copy_compact_parse(item))
            meta, recap = item
            if not meta:
                continue
            if meta["legacy"]:
                legacy_seen = True
                continue
            parsed[meta["id"]] = (meta, recap)
    if walked:
        # Исчезнувший файл уходит и из памяти: кэш не должен переживать своё основание.
        # Заодно уходит всё, что лежит вне нынешнего корня свёрток: стенды уводят BASE в
        # одноразовый каталог, и записи прежнего корня иначе копились бы до конца прогона.
        root = COMPACTS_DIR.as_posix() + "/"
        with _COMPACT_PARSE_LOCK:
            for stale in [k for k in _COMPACT_PARSE_CACHE
                          if not k.startswith(root)
                          or (k not in seen and any(k.startswith(d) for d in walked))]:
                del _COMPACT_PARSE_CACHE[stale]
    return parsed, legacy_seen


def _canonical_compact_graph(chat_id: str | int, *, presentable: bool = True,
                             evidence: dict | None = None,
                             parsed: tuple[dict[str, tuple[dict, str]], bool] | None = None
                             ) -> tuple[dict[str, tuple[dict, str]], bool]:
    """Return resolved non-legacy compacts bound to one place and its event spine.

    Место может состоять из нескольких ключей: пока ключ расщеплялся, свёртки одной
    комнаты писались под разными именами. Каждый компакт при этом проверяется под
    СВОИМ ключом — привязка «лежит там, где заявляет» не ослабляется ни на шаг;
    объединяется только результат.

    `evidence` и `parsed` можно передать готовыми: тогда снимок индекса и разбор
    файлов делаются ОДИН раз на весь ответ. Без этого два графа в одном вызове
    означали два обхода диска и два глобальных отпечатка — замер 21.08: три
    построения индекса на один `stream_status`, 0,96 с на 300 компактах, и путь
    ЗАПИСИ сообщения дорожал вдвое, потому что `rebuild_state` зовётся из
    `record_message` и `note_message_revision`.
    """
    parsed_pair = _parse_place_compacts(chat_id) if parsed is None else parsed
    if evidence is None:
        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
    return (_filter_compact_graph(parsed_pair[0], evidence, presentable=presentable),
            parsed_pair[1])


def _both_graphs(chat_id: str | int, *, evidence: dict | None = None, members=None, _ordinary=False
                 ) -> tuple[dict[str, tuple[dict, str]], dict[str, tuple[dict, str]], bool]:
    """(показ, покрытие, legacy) за ОДИН разбор файлов и ОДИН снимок индекса.

    Оба графа обязаны быть из одной эпохи: иначе состояние склеивается из двух
    разных моментов, а между ними успевает прийти сообщение.
    """
    parsed_pair = (_parse_place_compacts(chat_id) if members is None else
                   _parse_place_compacts(chat_id, members=members))
    if not parsed_pair[0]:
        return {}, {}, parsed_pair[1]
    if (_ordinary and evidence is None and os.name in ('posix', 'nt') and events_cache_enabled()
            and os.environ.get('PRAXIS_VOLATILE_ROOM_GRAPH', '1') == '1'):
        import room_graphs
        shown, covered = room_graphs.resolve(MEM_DIR, str(chat_id), parsed_pair[0],
                                             _filter_compact_graph)
        return shown, covered, parsed_pair[1]
    if evidence is None:
        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
    shown, covered = _filter_both_graphs(parsed_pair[0], evidence)
    return shown, covered, parsed_pair[1]


def _filter_both_graphs(parsed, evidence):
    return (_filter_compact_graph(parsed, evidence, presentable=True),
            _filter_compact_graph(parsed, evidence, presentable=False))


def _filter_compact_graph(parsed: dict[str, tuple[dict, str]], evidence: dict, *,
                          presentable: bool) -> dict[str, tuple[dict, str]]:
    strict_compacts = evidence.get("compacts") or {}
    # One resolver owns the trust decision.  The local reader above is only a
    # presentation parser; it must not admit a compact that the global,
    # duplicate-aware provenance index rejected or interpreted differently.
    # ДВА ГРАФА, ДВА ВОПРОСА — её решение 21.08.
    #   presentable=True  — «можно ли это показать и процитировать»: строго к текущей
    #                       ревизии. Живой кадр, formation, обычный recall/FTS.
    #   presentable=False — «было ли это уже свёрнуто»: покрытие для пересборки.
    # Сверка разобранной шапки с индексом провенанса остаётся в ОБОИХ режимах: она про
    # то, что файл соответствует канону, а не про свежесть ревизии.
    #
    # 05.12: граф спрашивает у индекса только ВАЛИДНОСТЬ свёрток — без упорядоченных
    # листьев и без полного вывода поддерева на каждом предке: для rolling-цепочки
    # это было Θ(n²) на каждый холодный индекс, под замком места (2856 поколений —
    # 360 с и больше). Решение то же, и принимает его тот же `_resolve_compact_node`;
    # подробно —
    # `memory_provenance.compact_validity_batch`. Полные ответы по-прежнему считает
    # `compact_evidence`/`compact_coverage`, но лишь когда их кто-то спрашивает.
    admitted = {
        compact_id: item
        for compact_id, item in parsed.items()
        if strict_compacts.get(compact_id) == item[0]
    }
    proved = memory_provenance.compact_validity_batch(
        admitted, evidence, require_current=presentable)
    parsed = {
        compact_id: item
        for compact_id, item in admitted.items()
        if proved.get(compact_id, {}).get("valid") is True
    }
    events = evidence.get("events") or {}
    current_event_ids = evidence.get("current_event_ids") or ()
    if presentable and not isinstance(current_event_ids, (set, frozenset)):
        current_event_ids = set(current_event_ids)
    resolved: dict[str, bool] = {}
    membership = {}
    places = evidence.get("places")

    def belongs(source, target):
        pair = (str(source), str(target))
        if pair not in membership:
            membership[pair] = memory_provenance.same_conversation(source, target, places)
        return membership[pair]

    # The resolver proves every child has strictly smaller depth. Recheck
    # local parser membership and event shape in dependency order.
    for compact_id in sorted(parsed, key=lambda cid: parsed[cid][0]["depth"]):
        meta = parsed[compact_id][0]
        ok = True
        if meta["source_event_ids"]:
            for event_id in meta["source_event_ids"]:
                row = events.get(event_id)
                # Свежесть ревизии — единственное, что различает два режима.
                # Схема, идентичность, вид события и принадлежность месту проверяются
                # ОДИНАКОВО: покрытие не значит «принимаем что попало», оно значит
                # «правка не отменяет того, что событие уже свёрнуто».
                if (not isinstance(row, dict)
                        or row.get("schema") != "praxis.life.event.v1"
                        or row.get("id") != event_id
                        or (presentable and event_id not in current_event_ids)
                        or not belongs(row.get("chat_id"), meta["chat_id"])
                        or row.get("kind") != "conversation_message"):
                    ok = False
                    break
        # The resolver has proved edge shape and counts. A child must also be in
        # this place's parsed graph, in both coverage and presentation modes.
        resolved[compact_id] = ok and all(resolved.get(child_id, False)
                                          for child_id in meta["source_compact_ids"])

    return {compact_id: item for compact_id, item in parsed.items() if resolved[compact_id]}


def rebuild_state(chat_id: str | int, *, _capture: _RevisionProjection | None = None) -> dict:
    """Reconstruct canonical hot/frontier, retaining unproved state-only bytes.

    Восстанавливается состояние МЕСТА: события собираются по всем его ключам, покрытыми
    считаются те, что уже вошли в любой канонический компакт места. Событие не может
    оказаться ни горячим, ни свёрнутым одновременно и не может пропасть — на этом
    инварианте держится вся миграция ключа.
    """
    place = str(place_key(chat_id))
    with _state_write_guard(place):
        if _capture is not None:
            return _rebuild_state_locked(place, _capture=_capture)
        return _rebuild_state_locked(place)


def _empty_window_delivery(row: dict) -> bool:
    """Recognize a zero-payload window delivery receipt, preserving its canon.

    Only its derived conversational projection is absent. Whitespace chunks,
    media markers, native deletions and nonempty/unproved messages retain the
    ordinary evidence rules; the event and its dedupe identity remain intact.
    """
    source_id = row.get("source_id")
    return (row.get("kind") == "conversation_message" and row.get("source") == "window"
            and row.get("direction") == "out" and row.get("text") == ""
            and isinstance(source_id, str)
            and bool(re.fullmatch(r"(?:deliver-[0-9]+|speech:[a-f0-9]{32})", source_id)))


def _foldable_hot_rows(messages, current_event_ids, covered_events
                       ) -> tuple[list[dict], list[dict]]:
    """Горячие строки, которые ДОКАЗУЕМЫ, и отдельно те, которые нет.

    Событие, невидимое индексу доказательств, в свёртку брать нельзя: такая свёртка
    не разрешается никогда, её события не становятся покрытыми и возвращаются в
    кольцо — вызов модели в минуту без движения памяти (замер 21.09, комната
    Ouroboros: три таких события на 152 и один и тот же блок, свёрнутый заново).
    """
    foldable: list[dict] = []
    unprovable: list[dict] = []
    for row in messages:
        event_id = str(row.get("id"))
        if event_id not in current_event_ids or event_id in covered_events:
            continue
        if _empty_window_delivery(row):
            continue
        if memory_provenance.event_row_indexable(row):
            foldable.append(row)
        else:
            unprovable.append(row)
    return foldable, unprovable


def _rebuild_state_locked(chat_id: str | int, *, persist: bool = True,
                          _capture: _RevisionProjection | None = None,
                          evidence: dict | None = None, draft: bool = False,
                          messages: list[dict] | None = None) -> dict:
    """Implementation of :func:`rebuild_state` under the exact-place state guard."""
    if messages is not None and (persist or evidence is None):
        raise ValueError('prepartitioned rows require offline evidence and a non-writing read')
    chat_id = str(chat_id)
    # Состав места, на котором мы сейчас пересоберём курсор, закрепляется в журнале.
    # Иначе достижимость исторических компактов из комнаты держалась бы на одном
    # реестре: он вправе уточниться, и блок молча выпал бы из её сводки — при том что
    # сам компакт остаётся каноническим (вторая адверсарка 25.07).
    if persist:
        bind_place(chat_id, _member_keys(chat_id))
    previous = _load_state(chat_id, rebuild=False)
    previous_hot = previous.get("hot") or []
    state = _default_state(chat_id)
    view = None
    if persist and evidence is None:
        import room_revisions
        view, messages = room_revisions.read(chat_id, chat_id.partition("__topic__")[0], _capture)
    elif messages is None:  # Offline migration can supply one strict partition.
        # Drafts may use cached rows; only a complete fresh comparison can publish.
        messages = iter_events(chat_id=chat_id, kinds={"conversation_message"}, strict=not (persist or draft),
                               **({"_capture": _capture} if _capture is not None else {}))
    if view is not None:
        current_event_ids = view.current
    else:
        current_messages = memory_provenance.current_conversation_events(messages)
        current_event_ids = {
            str(row.get("id")) for row in current_messages if str(row.get("id") or "")
        }
    # ПОКРЫТИЕ считается по одному графу, ПОКАЗ — по другому (её решение 21.08).
    #
    # `covered_events` берётся из графа ПОКРЫТИЯ: правка одного сообщения больше не
    # возвращает в горячее кольцо остальные девяносто девять событий свёртки. Новая
    # ревизия при этом остаётся горячей сама — она не покрыта ничем.
    #
    # `frontier` берётся из СТРОГОГО графа: свёртка, чьё исходное сообщение потом
    # правили, годна как покрытие, но её recap может нести прежний текст, и в текущей
    # памяти ему не место. Такая свёртка становится `needs_refresh` — она наблюдаема
    # через `refresh_debt`, не исчезает и не считается исправной.
    presentable, coverage, legacy_seen = _both_graphs(chat_id, evidence=evidence, _ordinary=persist)
    covered_metas = [item[0] for item in coverage.values()]
    shown_metas = [item[0] for item in presentable.values()]
    covered_events = {str(e) for m in covered_metas
                      for e in (m.get("source_event_ids") or [])}
    consumed_compacts = {str(c) for m in shown_metas
                         for c in (m.get("source_compact_ids") or [])}
    if view is not None:
        # All rows are unique on this path. Preserve the source order of just
        # the surviving hot set. Full id lookup and dedupe are independent.
        messages = view.uncovered(covered_events)
    foldable, unprovable = _foldable_hot_rows(messages, current_event_ids, covered_events)
    # Недоказуемая строка ОСТАЁТСЯ в кольце и в живой ленте — это сказанное, и из
    # разговора его убирать нельзя (первая попытка выкинуть их из кольца уронила
    # test_keat_native_ingress: из диалога пропал кусок разбитого ответа). Она только
    # помечена, и свёртка её не возьмёт. Порядок кольца — порядок ленты, поэтому
    # собираем обратно из `messages`, а не склейкой двух списков.
    marked = {str(row.get("id")) for row in unprovable}
    kept = marked | {str(row.get("id")) for row in foldable}
    state["hot"] = _conversation_hot_rows(
        row for row in messages if str(row.get("id")) in kept)
    if unprovable:
        for row in state["hot"]:
            if str(row.get("id")) in marked:
                row["unprovable"] = True
        log.warning(
            "место %s: %d событий индекс доказательств не принимает — в ленте они "
            "остаются, в свёртку не идут (%s)", chat_id, len(unprovable),
            ", ".join(sorted(marked)[:3]))
    # A rebuild proves canonical coverage, not coverage of bytes that exist only
    # in the old cursor. Keep those bytes explicitly unprovable: an unrelated
    # authored fold (including its prepare step) must not silently erase them.
    # Exact historical revisions, unlike changed/state-only rows, remain governed
    # by the canonical current/coverage graph and must not be resurrected.
    by_id = view.by_id if view is not None else {str(row.get("id")): row for row in messages}
    # Conflicting attribution is evidence, not another turn. Retain the full
    # rows in the same cursor, outside both the dialogue and fold pressure.
    # Even after a fold/edit, they must not play back as new messages.
    provenance = previous.get("provenance_residuals") or []
    residuals = {json.dumps(row, sort_keys=True, ensure_ascii=False) for row in provenance}
    for item in previous_hot:
        if not isinstance(item, dict):
            continue
        event = by_id.get(str(item.get("id")))
        same_speech = _same_speech(event, item)
        exact = same_speech and all(
            key not in item or str(item[key]) == str(event.get(field))
            for key, field in (("actor", "actor"), ("source", "source"), ("chat", "chat_id")))
        if not exact:
            # Old cursors can lack provenance columns. A recorded difference,
            # however, is not proved by matching text. Coalesce only exact
            # duplicates of the entire quarantined row, never by event ID.
            residual = dict(item, unprovable=True, state_residual=True)
            key = json.dumps(residual, sort_keys=True, ensure_ascii=False)
            if key not in residuals:
                target = provenance if same_speech else state["hot"]
                target.append(residual)
                residuals.add(key)
    if provenance:
        state["provenance_residuals"] = provenance
    all_rows = view.by_id.values() if view is not None else messages
    state["empty_delivery_receipts"] = [str(row["id"]) for row in all_rows
                                        if _empty_window_delivery(row)]
    state["frontier"] = [m for m in shown_metas
                         if str(m.get("id")) not in consumed_compacts]
    state["dedupe"] = (view.dedupe() if view is not None else [
        {"key": r.get("dedupe_key"), "id": r.get("id")} for r in messages
        if r.get("dedupe_key")][-400:])
    # A legacy event/compact proves imported content, not completion of its batch.
    # Reconciliation must not turn an interrupted bootstrap into a completion receipt.
    state["bootstrap_v1"] = bool(previous.get("bootstrap_v1"))
    if persist:
        _save_state(state)
        if _capture is not None:
            _capture.inputs = (
                state, _revision_graph_inputs(presentable, coverage, legacy_seen))
    return state


def is_state_file(path: Path) -> bool:
    """Это состояние разговора, а не чужой файл в том же каталоге?

    ⚠ `.state/life` — общий каталог. В нём лежит, например, `formation.request.json` —
    заявка владельца на переплавку, которую НИЧЕМ не восстановишь: она не производная от
    ленты. Прежний фильтр смотрел только на имя, `_safe` переписывал точку в
    подчёркивание, и заявка опознавалась как «расщеплённый ключ разговора». Смотрим
    внутрь файла: состояние — это `hot`-список и строковый `chat_id` (адверсарка 25.07).
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(data, dict) and isinstance(data.get("hot"), list)
            and isinstance(data.get("chat_id"), str))


def state_keys() -> list[str]:
    """Ключи разговоров, у которых есть состояние. Чужие файлы каталога не считаются."""
    if not STATE_DIR.exists():
        return []
    return sorted(path.stem for path in STATE_DIR.glob("*.json") if is_state_file(path))


def retire_split_states(*, dry_run: bool = False) -> dict:
    """Убрать состояния, оставшиеся от расщеплённого ключа. Не удаляет — отодвигает.

    Состояние читается по ключу МЕСТА, поэтому файлы веток после миграции никто не
    открывает. Оставить их — значит держать каталог, который утверждает, что у неё 243
    разговора, когда их 35. Переносим в `_pre_places/`: производное восстанавливается
    из событий и компактов, а откат должен оставаться возможным без бэкапа.

    Вызывается миграцией явно. Ничего не двигать само на импорте — данные не переезжают
    втихую.
    """
    moved, kept = [], []
    if not STATE_DIR.exists():
        return {"moved": [], "kept": [], "dry_run": dry_run}
    attic = STATE_DIR / "_pre_places"
    for path in sorted(STATE_DIR.glob("*.json")):
        key = path.stem
        if not is_state_file(path):
            continue                      # чужой файл в общем каталоге — не наше дело
        if _safe(place_key(key)) == key:
            kept.append(key)
            continue
        moved.append(key)
        if dry_run:
            continue
        attic.mkdir(parents=True, exist_ok=True)
        try:
            path.replace(attic / path.name)
        except OSError:
            log.debug("состояние %s не отодвинулось", key, exc_info=True)
    return {"moved": moved, "kept": kept, "dry_run": dry_run}


def has_life_memory(chat_id: str | int) -> bool:
    """Есть ли у места уже современный PASS 19 контур.

    Пустой current frontier внутри такого контура — осмысленная пустота: например,
    прежняя свёртка стала stale после edit/delete. Это не повод оживлять плоскую
    legacy-summary без ревизий. Legacy fallback допустим только пока ни state, ни
    compact-tree этого места ещё не существуют.
    """
    if _state_path(chat_id).exists():
        return True
    # A journal-only Bot API import may have no old cursor. An empty
    # account-scoped summary must not revive the pre-account flat recap.
    store = forks_runtime.active()
    if store is not None:
        import forks_botapi
        with store.lock:
            store.check(chat_id)
            if forks_botapi.present(store.db, store.resolve(chat_id)):
                return True
    return any(_compact_dir(member).exists() for member in _member_keys(chat_id))


def context_summary(chat_id: str | int, max_chars: int = 7000) -> str:
    """Current frontier, using the same pure projection as an epoch snapshot."""
    store = forks_runtime.active()
    if store is not None:
        import forks_folds
        import forks_botapi
        with store.lock:
            store.check(chat_id)
            place = store.resolve(chat_id)
            if not forks_botapi.present(store.db, place):
                return forks_folds.summary(store.db, place, max_chars)
        # A plain place key is not permission to read the union of historic
        # accounts. A caller in an existing SQL cut must not invert lock order.
        import forks_service
        account = forks_service._BOUND_ACCOUNT
        if not account or store.lock.depth or botapi_archive_guard is None:
            return ''
        wake = str(chat_id)
        with _group_archive(wake, account) as revisions:
            if revisions is None:
                return ''
            with store.lock:
                store.check(wake)
                allowed = forks_botapi.history_ids(store, wake, account, revisions, fold=True)
                frontier = forks_botapi._frontier(store.db, store.resolve(wake), allowed)
                return render_context_summary(frontier, max_chars=max_chars)
    if not has_life_memory(chat_id):
        return ""
    wake = str(chat_id)
    if wake.isdecimal() or _GROUP_KEY.fullmatch(wake):
        # A rollback retires SQL, not the account boundary. In a desktop
        # profile prove the same scoped leaves from the original journals.
        import forks_service
        account = forks_service._BOUND_ACCOUNT
        if botapi_archive_guard is not None or forks_service._mode(MEM_DIR) == 'legacy':
            evidence = memory_provenance.claim_evidence_index(MEM_DIR)
            peer = wake.partition('__topic__')[0]
            if (any(k.endswith(':' + peer) for k in evidence.get('_botapi_by_peer', ())) or
                    any(e.get('chat_id') == wake and e.get('meta', {}).get('telegram_account')
                        for e in evidence['events'].values())):
                if not account or botapi_archive_guard is None:
                    return ''
                with _group_archive(wake, account) as revisions:
                    if revisions is None:
                        return ''
                    with _state_write_guard(place_key(wake)):
                        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
                        includes = ((lambda origin, mid: origin == wake) if wake.isdecimal() else
                                    group_compact_scope(wake, botapi_account=account)[1])
                        eligible = _botapi_ids(wake, account, revisions, evidence, includes, fold=True)
                        scoped = {key: evidence[key] for key in ('events', 'compacts', 'places')}
                        scoped['current_event_ids'] = eligible
                        shown, _, _ = _both_graphs(place_key(wake), evidence=scoped)
                        return render_context_summary(shown, max_chars=max_chars)
    canonical, _legacy_seen = _canonical_compact_graph(chat_id)
    return render_context_summary(canonical, max_chars=max_chars)


def _summary_block(meta, recap):
    quality = "DEGRADED SOURCE EXCERPT" if meta["degraded"] else "CURRENT RECAP"
    return (f"[compact {meta['id']} · tier {meta['tier']} · depth {meta['depth']}"
            f"{' · continued' if meta['continued'] else ''} · {quality}]\n{recap}")


def _summary_keep(widest, newest, remaining):
    """Pairs of (key, chars); stop as soon as the next complete block won't fit."""
    key, size = widest
    yield key
    used = size + 2
    for other, size in newest:
        if other == key:
            continue
        if used + size + 2 > remaining:
            break
        yield other
        used += size + 2


@frame_language.pinned
def render_context_summary(canonical: dict, max_chars: int = 7000, *, frontier_size=None) -> str:
    """Pure recap projection over one already-read presentable graph."""
    consumed = {
        source_id for meta, _recap in canonical.values()
        for source_id in meta["source_compact_ids"]
    }
    frontier = sorted((item for compact_id, item in canonical.items() if compact_id not in consumed),
                      key=lambda item: (_epoch(item[0].get("first_ts"))
                                        or _epoch(item[0].get("created_at")), item[0].get("id", "")))
    blocks = [_summary_block(meta, recap) for meta, recap in frontier]
    if not blocks:
        return ""
    try:
        limit = max(0, int(max_chars))
    except (TypeError, ValueError):
        limit = 7000
    if limit <= len(_CONTINUITY_WARNING) + 2:
        return _CONTINUITY_WARNING[:limit]
    remaining = limit - len(_CONTINUITY_WARNING) - 2
    # ⚠ Здесь было `body[-remaining:]` — сырой посимвольный хвост склеенных блоков.
    # Под давлением бюджета сводка начиналась посреди фразы, а заголовок первого
    # компакта превращался в огрызок вроде `-8a18ea57`, который модель могла
    # процитировать как провенанс. Пакуем ЦЕЛЫМИ блоками от свежих к старым и честно
    # называем, сколько выпало, вместо того чтобы делать вид, что не выпало ничего.
    # 25.09: упаковка «свежее к старому» выкидывала первым самый ШИРОКИЙ блок — верхний
    # ярус, у которого first_ts самый ранний. Замер на AbstractDL: фронтир 22 блока,
    # 152 тыс. знаков; в кадр ехали полтора вчерашних листа, а память комнаты за два
    # месяца (tier 4, 6 493 события) — никогда. «Ты же бесокот…» — и она не знала.
    # Теперь сначала гарантирован самый широкий по охвату блок (её долгая память места),
    # остаток бюджета — свежим к старому; показ — по хронологии, выпавшее названо.
    widest = max(range(len(blocks)),
                 key=lambda i: (int(frontier[i][0].get("event_count") or 0),
                                int(frontier[i][0].get("tier") or 0), i))
    newest = ((i, len(blocks[i])) for i in reversed(range(len(blocks))))
    kept_idx = _summary_keep((widest, len(blocks[widest])), newest, remaining)
    kept = [blocks[i] for i in sorted(kept_idx)]
    total = len(blocks) if frontier_size is None else frontier_size
    dropped = total - len(kept)
    head = _CONTINUITY_WARNING
    if dropped:
        head += "\n[" + frame_language.text('life.summary_cut', kept=len(kept), total=total) + "]"
    body = "\n\n".join(kept)
    if len(body) > remaining:      # один блок крупнее всего бюджета — режем его явно
        body = body[:max(0, remaining - 40)] + "\n…[" + frame_language.text('life.clipped') + "]"
    return (head + "\n\n" + body).strip()


def provenance_for_path(path: str | Path) -> list[str]:
    p = Path(path)
    meta = read_artifact_meta(p)
    return [str(x) for x in (meta.get("source_event_ids") or []) +
            (meta.get("source_compact_ids") or [])]


def _refresh_digest(values: Iterable[str]) -> str:
    payload = json.dumps(list(values), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _refresh_logical_target(row: dict) -> tuple[str, str]:
    """Логический ключ цели и ПИР, которому этот ключ принадлежит.

    Ключ и пир складываются в одном месте и отдаются вместе, потому что приём
    текущей ревизии сверяет ПИР, а не префикс уже собранной строки. Иначе формат
    ключа нельзя поменять, не уронив приём молча: замечание иммунитета к правке
    08497113 (21.09) — `startswith("telegram:{chat}:")` ещё и крал чужую строку,
    если ключ места оказывался префиксом другого пира.

    Пир пустой у событий без телеграмной родословной — такие берутся запасным
    фильтром по chat_id, как и раньше.
    """
    lineage = memory_provenance.telegram_message_key(row)
    if lineage is not None:
        return f"telegram:{lineage[0]}:{lineage[1]}", str(lineage[0])
    return f"event:{str(row.get('id') or '')}", ""


def _refresh_logical_id(row: dict) -> str:
    return _refresh_logical_target(row)[0]


def _refresh_current_targets(events: dict, current_ids, chat: str) -> dict[str, dict]:
    """Текущие ревизии ЭТОГО места, разложенные по логической цели.

    Приём решает lineage-ключ ревизии: если её пир — это же место, ревизия наша,
    даже когда строка записана через маршрут ветки (двойное delete под корнем и
    топиком, записка 21.09). Изменчивый chat_id остаётся запасным фильтром через
    `_same_conversation` — он же пускает события без телеграмной родословной.
    """
    chat = str(chat)
    current: dict[str, dict] = {}
    # One membership lookup per distinct origin in THIS snapshot. A later call
    # observes new durable bindings; no process-global membership cache is valid.
    membership: dict[str, bool] = {}
    for event_id in current_ids:
        row = events.get(str(event_id))
        if not isinstance(row, dict) or row.get("kind") != "conversation_message":
            continue
        logical_id, peer = _refresh_logical_target(row)
        if peer and peer == chat:
            current[logical_id] = row
            continue
        origin = str(row.get("chat_id"))
        if origin not in membership:
            membership[origin] = _same_conversation(origin, chat)
        if membership[origin]:
            current[logical_id] = row
    return current


def _refresh_graph_leaves(compact_id: str, graph: dict[str, tuple[dict, str]],
                          memo: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """Walk a validated graph in history order, including inherited and direct events.

    06.12. В `memo` остаётся только спрошенная свёртка. Прежде запоминалась каждая пройденная:
    у rolling-поколения i листья занимают i мест, и на цепочке из n поколений это n²/2 ссылок
    (2856 — 4,1 млн) на каждом снимке просроченного места. Ответ тот же: дети по порядку
    наследования, затем свои события; свёртка, уже попавшая в `memo`, берётся оттуда.
    """
    if compact_id in memo:
        return memo[compact_id]
    leaves: list[str] = []
    pending = [(compact_id, False)]
    while pending:
        cid, children_done = pending.pop()
        if cid in memo:
            leaves.extend(memo[cid])
        elif children_done:
            # Rolling extends inherited history in this order. Refresh uses
            # it both for exact source selection and replacement matching.
            leaves.extend(graph[cid][0]["source_event_ids"])
        else:
            pending.append((cid, True))
            pending.extend((child, False)
                           for child in reversed(graph[cid][0]["source_compact_ids"]))
    memo[compact_id] = result = tuple(leaves)
    return result


class _PresentableLeaves:
    """Листья показной свёртки в порядке истории — по требованию, а не все сразу.

    05.12.2026. Прежде `_refresh_snapshot` разбирал листья ВСЕХ показных свёрток места на
    каждом снимке. У rolling-цепочки поколение i наследует i листьев, и на 2856 поколениях
    это 4,08 млн скопированных ссылок — Θ(n²) — даже когда просроченных групп нет и
    листья никто не спросит. Спрашивают их только кандидаты замены по целям группы
    (`_refresh_candidate_positions`), и только те кандидаты, что попали в выбор.
    Ответ тот же: `get` показной свёртки отдаёт её упорядоченные листья, прочей — `default`.

    06.12.2026. Как только группа просрочена, кандидаты замены спрашивают листья каждого
    показного предка своих целей — а это вся длинная цепочка, и снова n²/2. Теперь
    `target_positions` отвечает на вопрос кандидата (`_refresh_candidate_positions`) без
    листьев: см. `_refresh_target_positions`. `get` остаётся тем же ответом для тех,
    кому нужны именно листья.
    """

    __slots__ = ("_graph", "_memo")

    def __init__(self, graph: dict[str, tuple[dict, str]]) -> None:
        self._graph = graph
        self._memo: dict[str, tuple[str, ...]] = {}

    def get(self, compact_id: str, default=None):
        if compact_id not in self._graph:
            return default
        return _refresh_graph_leaves(compact_id, self._graph, self._memo)

    def target_positions(self, compact_id: str, target_pos: dict[str, int], memo: dict | None = None):
        """Ответ `_refresh_candidate_positions` для показной свёртки этого графа, без листьев."""
        if compact_id not in self._graph:
            return None
        ordered = _refresh_target_positions(compact_id, self._graph, target_pos,
                                            {} if memo is None else memo)
        if not ordered or ordered is _REFRESH_UNORDERED:
            return None
        return set(ordered)


class _RefreshCandidates:
    """Показные свёртки, у которых событие лежит в листьях (своё или унаследованное).

    Тот же справочник, что прежний `candidate_by_event`, собранный по требованию.
    Листья свёртки — её собственные события и листья её детей, значит кандидат — это
    владелец события и все его показные предки; трёх словарей линейного размера хватает,
    чтобы собрать их для одного события, когда его спросят. Ответ тот же множество."""

    __slots__ = ("_graph", "_holders", "_parents", "_memo")

    def __init__(self, graph: dict[str, tuple[dict, str]]) -> None:
        self._graph = graph
        self._holders: dict[str, set[str]] | None = None
        self._parents: dict[str, list[str]] = {}
        self._memo: dict[str, set[str]] = {}

    def _prepare(self) -> None:
        holders: dict[str, set[str]] = {}
        parents: dict[str, list[str]] = {}
        for compact_id, (meta, _recap) in self._graph.items():
            for event_id in meta["source_event_ids"]:
                holders.setdefault(str(event_id), set()).add(compact_id)
            for child_id in meta["source_compact_ids"]:
                parents.setdefault(str(child_id), []).append(compact_id)
        self._holders, self._parents = holders, parents

    def get(self, event_id, default=None):
        event_id = str(event_id)
        found = self._memo.get(event_id)
        if found is None:
            if self._holders is None:
                self._prepare()
            found = set()
            pending = list(self._holders.get(event_id, ()))
            while pending:
                compact_id = pending.pop()
                if compact_id not in found:
                    found.add(compact_id)
                    pending.extend(self._parents.get(compact_id, ()))
            self._memo[event_id] = found
        return found


class _RefreshCandidatesBefore:
    """Тот же справочник глазами старой расписки: свёртки, написанные не позже её."""

    __slots__ = ("_base", "_stamp")

    def __init__(self, base, stamp: str) -> None:
        self._base = base
        self._stamp = stamp

    def get(self, event_id, default=None):
        found = self._base.get(event_id, default)
        if not found:
            return found
        return {compact_id for compact_id in found
                if compact_id.split("-", 2)[1] <= self._stamp}


def _refresh_stale_subtree(root_id: str, coverage: dict[str, tuple[dict, str]],
                           stale: set[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    pending = [root_id]
    while pending:
        compact_id = pending.pop()
        if compact_id in seen:
            continue
        seen.add(compact_id)
        if compact_id in stale:
            ordered.append(compact_id)
        item = coverage.get(compact_id)
        if item:
            pending.extend(str(child) for child in reversed(item[0].get("source_compact_ids") or ()))
    return ordered


def _refresh_roots(coverage: dict[str, tuple[dict, str]], stale: set[str]) -> list[str]:
    consumed = {
        str(child_id)
        for compact_id in stale
        for child_id in (coverage[compact_id][0].get("source_compact_ids") or ())
        if str(child_id) in stale
    }
    return sorted(stale - consumed, reverse=True)


#: Итог свёртки в `_refresh_target_positions`: цели среди её листьев идут не по порядку истории
#: либо повторяются — кандидатом такая свёртка не годится (как и при полном списке листьев).
_REFRESH_UNORDERED = object()


def _refresh_target_positions(compact_id: str, graph: dict[str, tuple[dict, str]],
                              target_pos: dict[str, int], memo: dict) -> list[int] | object:
    """Позиции целей группы среди листьев свёртки — в порядке истории — либо `_REFRESH_UNORDERED`.

    Тот же ответ, что у полного списка листьев: у свёртки это позиции её детей (по порядку
    наследования), затем её собственных событий; пустой список — целей среди листьев нет.
    Считается снизу вверх и хранится в `memo` на вызов (одна группа). Итог каждой свёртки —
    не длиннее числа целей, а не все её листья, поэтому длинная цепочка стоит поколение,
    а не поколение, взятое столько раз, сколько у него листьев (06.12, n²/2 → n).
    """
    pending = [(compact_id, False)]
    while pending:
        cid, children_done = pending.pop()
        if cid in memo:
            continue
        meta = graph[cid][0]
        children = meta["source_compact_ids"]
        if not children_done:
            pending.append((cid, True))
            pending.extend((child, False) for child in reversed(children) if child not in memo)
            continue
        ordered: list[int] | object = []
        for child in children:
            part = memo[child]
            if part is _REFRESH_UNORDERED:
                ordered = _REFRESH_UNORDERED
                break
            ordered.extend(part)
        if ordered is not _REFRESH_UNORDERED:
            ordered.extend(target_pos[str(event_id)] for event_id in meta["source_event_ids"]
                           if str(event_id) in target_pos)
            if any(later <= earlier for earlier, later in zip(ordered, ordered[1:])):
                ordered = _REFRESH_UNORDERED
        memo[cid] = ordered
    return memo[compact_id]


def _refresh_candidate_positions(compact_id: str, target_pos: dict[str, int],
                                 presentable_leaves, memo: dict | None = None) -> set[int] | None:
    fast = getattr(presentable_leaves, "target_positions", None)
    if fast is not None:
        return fast(compact_id, target_pos, memo)
    leaves = presentable_leaves.get(compact_id)
    if not leaves:
        return None
    ordered = [target_pos[event_id] for event_id in leaves if event_id in target_pos]
    if not ordered or ordered != sorted(ordered) or len(ordered) != len(set(ordered)):
        return None
    return set(ordered)


def _refresh_choose_replacements(group: dict, snapshot: dict,
                                 initial: Iterable[str] = ()) -> tuple[list[str], set[int]]:
    target_ids = group["target_ids"]
    target_pos = {event_id: index for index, event_id in enumerate(target_ids)}
    positions: dict = {}                    # ответы кандидатов этой группы, по одному на свёртку
    chosen: dict[str, set[int]] = {}
    covered: set[int] = set()
    for compact_id in dict.fromkeys(initial):
        indexes = _refresh_candidate_positions(
            compact_id, target_pos, snapshot["presentable_leaves"], positions)
        if indexes is None or indexes & covered:
            continue
        chosen[compact_id] = indexes
        covered.update(indexes)
    candidate_ids: set[str] = set()
    for event_id in target_ids:
        candidate_ids.update(snapshot["candidate_by_event"].get(event_id, ()))
    candidate_ids.difference_update(chosen)
    choices: list[tuple[int, int, str, set[int]]] = []
    for compact_id in candidate_ids:
        indexes = _refresh_candidate_positions(
            compact_id, target_pos, snapshot["presentable_leaves"], positions)
        if indexes is not None:
            choices.append((-len(indexes), min(indexes), compact_id, indexes))
    for _neg_count, _first, compact_id, indexes in sorted(choices):
        if indexes & covered:
            if not indexes - covered:
                continue
            # A strict parent may extend coverage by replacing its own pinned
            # descendants, not by displacing an unrelated overlapping recap.
            graph = snapshot["presentable"]
            pending = list(graph[compact_id][0]["source_compact_ids"])
            if not pending:
                continue
            overlapping = {cid for cid, positions in chosen.items() if positions & indexes}
            descendants: set[str] = set()
            while pending and not overlapping <= descendants:
                child_id = pending.pop()
                if child_id not in descendants:
                    descendants.add(child_id)
                    pending.extend(graph[child_id][0]["source_compact_ids"])
            if not all(cid in descendants and chosen[cid] <= indexes for cid in overlapping):
                continue
            for cid in overlapping:
                del chosen[cid]
        chosen[compact_id] = indexes
        covered.update(indexes)
    return sorted(chosen, key=lambda cid: (min(chosen[cid]), cid)), covered


def _refresh_validate_receipt(row: dict, group: dict, snapshot: dict) -> dict | None:
    meta = row.get("meta")
    group_id = group["group_id"]
    allowed_keys = {
        "schema", "id", "ts", "kind", "stream", "chat_id", "actor", "direction",
        "text", "source", "source_id", "salience", "refs", "meta",
    }
    if (set(row) != allowed_keys
            or row.get("schema") != "praxis.life.event.v1"
            or not _EVENT_ID_RE.fullmatch(str(row.get("id") or ""))
            or not _UTC_MILLIS_RE.fullmatch(str(row.get("ts") or ""))
            or row.get("kind") != "memory_compact_refresh"
            or str(row.get("chat_id") or "") != snapshot["chat_id"]
            or row.get("stream") != _safe(snapshot["chat_id"])
            or row.get("actor") != "Praxis"
            or row.get("direction") != "internal"
            or row.get("source") != "memory_life"
            or row.get("salience") != 2
            or str(row.get("source_id") or "") != group_id
            or row.get("text") != f"Compact refresh group: {group_id}"
            or not isinstance(meta, dict)
            or set(meta) != _COMPACT_REFRESH_META_KEYS):
        return None
    replacements = meta.get("replacement_compact_ids")
    if (meta.get("schema") != _COMPACT_REFRESH_SCHEMA
            or meta.get("group_id") != group_id
            or meta.get("coverage_root_ids") != group["root_ids"]
            or meta.get("stale_compact_ids") != group["stale_ids"]
            or type(meta.get("logical_target_count")) is not int
            or meta.get("logical_target_count") != len(group["logical_ids"])
            or meta.get("logical_target_ids_sha256") != _refresh_digest(group["logical_ids"])
            or type(meta.get("target_event_count")) is not int
            or meta.get("target_event_count") != len(group["target_ids"])
            or meta.get("target_event_ids_sha256") != _refresh_digest(group["target_ids"])
            or type(replacements) is not list or not replacements
            or any(type(item) is not str or not _COMPACT_ID_RE.fullmatch(item)
                   for item in replacements)
            or len(replacements) != len(set(replacements))
            or row.get("refs") != group["stale_ids"] + replacements):
        return None
    # Validate the exact structural choice the writer could have made when this receipt
    # was appended.  Later strict compacts must not retroactively invalidate an older
    # receipt, so candidates whose immutable id timestamp is newer than the receipt are
    # excluded.  This proves canonical shape, not cryptographic caller identity.
    receipt_stamp = str(row["id"]).split("-", 2)[1]
    historical = dict(snapshot)
    # Та же выборка «не позже расписки», без разбора всего справочника: свёртка
    # отсеивается в момент, когда её спрашивают по цели группы (05.12).
    historical["candidate_by_event"] = _RefreshCandidatesBefore(
        snapshot["candidate_by_event"], receipt_stamp)
    initial = list((group.get("receipt") or {}).get("replacement_compact_ids") or ())
    canonical, _canonical_covered = _refresh_choose_replacements(
        group, historical, initial)
    if replacements != canonical:
        return None
    target_pos = {event_id: index for index, event_id in enumerate(group["target_ids"])}
    covered: set[int] = set()
    previous_first = -1
    positions: dict = {}
    for compact_id in replacements:
        indexes = _refresh_candidate_positions(
            compact_id, target_pos, snapshot["presentable_leaves"], positions)
        if indexes is None or indexes & covered:
            return None
        first = min(indexes)
        # The writer emits replacement chunks in logical-target order. We require that
        # stable shape, but deliberately do not require one globally optimal partition:
        # a later strict compact must not retroactively invalidate an older receipt.
        if first <= previous_first:
            return None
        previous_first = first
        covered.update(indexes)
    return {
        "receipt_event_id": str(row.get("id") or ""),
        "replacement_compact_ids": list(replacements),
        "covered_positions": covered,
        "refreshed_count": len(covered),
        "remaining_count": len(group["target_ids"]) - len(covered),
        "ts": str(row.get("ts") or ""),
    }


def _refresh_snapshot(chat_id: str, *, evidence: dict | None = None,
                      _debt_only: bool = False) -> dict:
    """Full view by default. A debt poll only needs global IDs for stale roots."""
    chat = str(place_key(chat_id))
    if _debt_only and evidence is None:
        # Exactly the same member/legacy rules as _both_graphs. Without a local
        # candidate neither proof graph can contain a node. Never cache absence.
        parsed, _ = _parse_place_compacts(chat)
        if parsed:
            evidence = memory_provenance.claim_evidence_index(MEM_DIR)
            presentable, coverage = _filter_both_graphs(parsed, evidence)
        else:
            evidence, presentable, coverage = {}, {}, {}
    else:
        evidence = evidence or memory_provenance.claim_evidence_index(MEM_DIR)
        presentable, coverage, _legacy = _both_graphs(chat, evidence=evidence)
    return _refresh_from_graphs(chat, evidence, presentable, coverage, _debt_only=_debt_only)


def _refresh_from_graphs(chat, evidence, presentable, coverage, *, _debt_only=False, receipts=None,
                         receipts_only=False):
    events = evidence.get("events") or {}

    # 05.12: листья показных свёрток и «событие → кандидаты» строятся по требованию —
    # их спрашивают только кандидаты замены просроченной группы (см. классы выше).
    presentable_leaves = _PresentableLeaves(presentable)
    candidate_by_event = _RefreshCandidates(presentable)
    coverage_leaves: dict[str, tuple[str, ...]] = {}

    stale = set(coverage) - set(presentable)
    roots = _refresh_roots(coverage, stale)
    # Only stale roots can request logical targets from the global index.
    current_ids = (set(str(x) for x in (evidence.get("current_event_ids") or ()))
                   if roots or not _debt_only else set())
    current_by_logical = _refresh_current_targets(events, current_ids, chat) if roots else {}
    infos: list[dict] = []
    identity_owner: dict[str, int] = {}
    parent = list(range(len(roots)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for index, root_id in enumerate(roots):
        leaves = _refresh_graph_leaves(root_id, coverage, coverage_leaves)
        logical_ids: list[str] = []
        seen: set[str] = set()
        error = ""
        for event_id in leaves:
            row = events.get(event_id)
            if not isinstance(row, dict):
                error = "missing_coverage_leaf"
                break
            logical_id = _refresh_logical_id(row)
            if logical_id not in seen:
                seen.add(logical_id)
                logical_ids.append(logical_id)
                if logical_id in identity_owner:
                    union(index, identity_owner[logical_id])
                else:
                    identity_owner[logical_id] = index
        meta = coverage[root_id][0]
        infos.append({"root_id": root_id, "logical_ids": logical_ids, "error": error,
                      "order": (str(meta.get("first_ts") or ""),
                                str(meta.get("created_at") or ""), root_id)})

    components: dict[int, list[dict]] = {}
    for index, info in enumerate(infos):
        components.setdefault(find(index), []).append(info)
    groups: dict[str, dict] = {}
    artifact_group: dict[str, str] = {}
    for component in components.values():
        component.sort(key=lambda item: item["order"])
        logical_ids: list[str] = []
        seen_logical: set[str] = set()
        errors = [item["error"] for item in component if item["error"]]
        for item in component:
            for logical_id in item["logical_ids"]:
                if logical_id not in seen_logical:
                    seen_logical.add(logical_id)
                    logical_ids.append(logical_id)
        target_rows: list[dict] = []
        if not errors:
            for logical_id in logical_ids:
                row = current_by_logical.get(logical_id)
                if not isinstance(row, dict):
                    errors.append("current_projection_unavailable")
                    break
                target_rows.append(row)
        if not logical_ids:
            errors.append("empty_current_projection")
        root_ids = [item["root_id"] for item in component]
        stale_ids: list[str] = []
        seen_stale: set[str] = set()
        for root_id in root_ids:
            for compact_id in _refresh_stale_subtree(root_id, coverage, stale):
                if compact_id not in seen_stale:
                    seen_stale.add(compact_id)
                    stale_ids.append(compact_id)
        group_id = _refresh_digest(logical_ids)
        group = {
            "group_id": group_id, "root_ids": root_ids, "stale_ids": stale_ids,
            "logical_ids": logical_ids, "target_rows": target_rows,
            "target_ids": [str(row.get("id") or "") for row in target_rows],
            "target_error": errors[0] if errors else "", "receipt": {},
        }
        groups[group_id] = group
        for compact_id in stale_ids:
            artifact_group[compact_id] = group_id

    snapshot = {
        "chat_id": chat, "evidence": evidence, "events": events,
        "current_ids": current_ids, "presentable": presentable, "coverage": coverage,
        "presentable_leaves": presentable_leaves, "coverage_leaves": coverage_leaves,
        "candidate_by_event": candidate_by_event, "stale": stale, "groups": groups,
        "artifact_group": artifact_group,
    }
    receipts_by_group: dict[str, list[dict]] = {}
    for row in (receipts(groups) if receipts is not None else events.values() if groups else ()):
        if isinstance(row, dict) and row.get("kind") == "memory_compact_refresh":
            receipts_by_group.setdefault(str(row.get("source_id") or ""), []).append(row)
    resolved_stale: set[str] = set()
    for group_id, group in groups.items():
        valid_receipts: list[dict] = []
        for row in sorted(receipts_by_group.get(group_id, ()),
                          key=lambda item: str(item.get("id") or "")):
            validation_group = dict(group)
            if valid_receipts:
                validation_group["receipt"] = max(
                    valid_receipts,
                    key=lambda item: (item["refreshed_count"], item["receipt_event_id"]),
                )
            receipt = _refresh_validate_receipt(row, validation_group, snapshot)
            if receipt is not None:
                valid_receipts.append(receipt)
        if valid_receipts:
            group["receipt"] = max(
                valid_receipts,
                key=lambda item: (item["refreshed_count"], item["receipt_event_id"]),
            )
        group["receipt_complete"] = bool(
            group["receipt"] and group["receipt"].get("remaining_count") == 0)
        if group["receipt_complete"]:
            resolved_stale.update(group["stale_ids"])
        # Admission and receipt writes only project work proven complete. Do
        # not plan new replacements for every group as a side effect of boot.
        if not receipts_only:
            initial = list(group["receipt"].get("replacement_compact_ids") or ())
            replacements, covered = _refresh_choose_replacements(group, snapshot, initial)
            group["replacement_compact_ids"] = replacements
            group["covered_positions"] = covered
            group["refreshed_count"] = len(covered)
            group["remaining_count"] = len(group["target_ids"]) - len(covered)
    snapshot["resolved_stale"] = resolved_stale
    snapshot["unresolved_groups"] = [
        group for group in groups.values() if not group["receipt_complete"]]
    snapshot["unresolved_artifacts"] = stale - resolved_stale
    return snapshot


def _append_refresh_receipt(chat_id: str, group: dict,
                            replacement_ids: list[str]) -> dict:
    meta = {
        "schema": _COMPACT_REFRESH_SCHEMA,
        "group_id": group["group_id"],
        "coverage_root_ids": list(group["root_ids"]),
        "stale_compact_ids": list(group["stale_ids"]),
        "logical_target_count": len(group["logical_ids"]),
        "logical_target_ids_sha256": _refresh_digest(group["logical_ids"]),
        "target_event_count": len(group["target_ids"]),
        "target_event_ids_sha256": _refresh_digest(group["target_ids"]),
        "replacement_compact_ids": list(replacement_ids),
    }
    return append_event(
        "memory_compact_refresh", chat_id=chat_id,
        text=f"Compact refresh group: {group['group_id']}", source="memory_life",
        source_id=group["group_id"], refs=group["stale_ids"] + replacement_ids,
        meta=meta,
    )


def _refresh_group(snapshot: dict, group_id: str) -> dict | None:
    group = snapshot["groups"].get(group_id)
    return group if isinstance(group, dict) else None


def _refresh_api_result(snapshot: dict, group: dict, *, reason: str, ok: bool,
                        chunk_limit: int, chunks_written: int = 0,
                        new_compact_ids: list[str] | None = None,
                        receipt: dict | None = None, scope: str = "target_group") -> dict:
    return {
        "ok": ok, "reason": reason, "scope": scope,
        "group_id": group.get("group_id"), "coverage_root_ids": group.get("root_ids", []),
        "max_chunks": chunk_limit, "chunks_written": chunks_written,
        "new_compact_ids": list(new_compact_ids or ()),
        "receipt_written": receipt is not None,
        "receipt_event_id": str((receipt or group.get("receipt") or {}).get(
            "id") or (group.get("receipt") or {}).get("receipt_event_id") or ""),
        "target_count": len(group.get("target_ids") or ()),
        "refreshed_count": int(group.get("refreshed_count") or 0),
        "remaining_count": int(group.get("remaining_count") or 0),
        "target_remaining_count": int(group.get("remaining_count") or 0),
        "replacement_compact_ids": list(group.get("replacement_compact_ids") or ()),
        "room_unresolved_group_count": len(snapshot.get("unresolved_groups") or ()),
        "room_needs_refresh": len(snapshot.get("unresolved_artifacts") or ()),
    }


def refresh_compacts(chat_id: str | int, compact_id: str | None = None, *,
                     max_chunks: int = 1) -> dict:
    """Boundedly refresh one logical stale group; evaluator work stays unlocked.

    An explicitly addressed stale compact is a repair of existing canonical
    material: evaluator failure or a degraded result aborts the whole invocation
    before any replacement compact or refresh receipt is written.  Ordinary
    background refresh retains its deterministic fallback.
    """
    return {"ok": False, "reason": "acting_author_required", "chunks_written": 0}


def refresh_debt(chat_id: str | int, *, evidence: dict | None = None) -> dict:
    """Exact unresolved stale artifacts, grouped by their current logical target."""
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        with forks_inspect.cut(store, chat_id) as place:
            return _refresh_debt_result(forks_inspect.refresh_snapshot(store, place))
    snapshot = _refresh_snapshot(str(place_key(chat_id)), evidence=evidence, _debt_only=True)
    return _refresh_debt_result(snapshot)


def _refresh_debt_result(snapshot):
    stale = sorted(snapshot["unresolved_artifacts"], reverse=True)
    rows = []
    for compact_id in stale[:_REFRESH_SAMPLE]:
        group = snapshot["groups"][snapshot["artifact_group"][compact_id]]
        leaves = _refresh_graph_leaves(compact_id, snapshot["coverage"], snapshot["coverage_leaves"])
        superseded = [event_id for event_id in leaves
                      if event_id not in snapshot["current_ids"]]
        replacements = list(group["replacement_compact_ids"])
        rows.append({
            "compact_id": compact_id,
            "coverage_root_id": group["root_ids"][0] if group["root_ids"] else compact_id,
            "coverage_root_ids": list(group["root_ids"]),
            "group_id": group["group_id"],
            "reason": "superseded_source_revision" if superseded else "not_presentable",
            "superseded_event_ids": superseded[:_REFRESH_SAMPLE],
            "superseded_total": len(superseded),
            "superseded_truncated": len(superseded) > _REFRESH_SAMPLE,
            "target_count": len(group["target_ids"]),
            "refreshed_count": group["refreshed_count"],
            "remaining_count": group["remaining_count"],
            "replacement_compact_ids": replacements[:_REFRESH_SAMPLE],
            "replacement_total": len(replacements),
            "replacement_truncated": len(replacements) > _REFRESH_SAMPLE,
        })
    return {
        "chat_id": snapshot["chat_id"],
        "covered": snapshot.get("covered_count", len(snapshot["coverage"])),
        "presentable": snapshot.get("presentable_count", len(snapshot["presentable"])),
        "needs_refresh": len(stale),
        "resolved_stale": snapshot.get("resolved_count", len(snapshot["resolved_stale"])),
        "unresolved_group_count": len(snapshot["unresolved_groups"]),
        "sample": rows, "sample_order": "newest_first",
        "sample_truncated": len(stale) > _REFRESH_SAMPLE,
    }


def _state_status(chat_id: str | int, *, state: dict | None = None) -> dict:
    """Дешёвая агрегатная телеметрия из уже сохранённого курсора.

    `status()` обслуживает панель по сотням streams и не должен синхронно доказывать
    каждый compact. Exact covered/presentable/needs_refresh остаются в адресных
    `stream_status()` / `refresh_debt()`.
    """
    state = state if isinstance(state, dict) else _load_state(chat_id, rebuild=True)
    tiers: dict[str, int] = {}
    for item in state.get("frontier") or []:
        key = str(item.get("tier") or 1)
        tiers[key] = tiers.get(key, 0) + 1
    return {"chat_id": str(chat_id), "hot": len(state.get("hot") or []),
            "hot_tokens": sum(int(x.get("tokens") or 0) for x in state.get("hot") or []),
            "frontier": len(state.get("frontier") or []), "tiers": tiers,
            "bootstrap": bool(state.get("bootstrap_v1"))}


def stream_status(chat_id: str | int, *, evidence: dict | None = None) -> dict:
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        with forks_inspect.cut(store, chat_id) as place:
            out = forks_inspect.stream(store.db, place)
            debt = _refresh_debt_result(forks_inspect.refresh_snapshot(store, place))
    else:
        if evidence is None:
            evidence = memory_provenance.claim_evidence_index(MEM_DIR)
        out = _state_status(chat_id)
        debt = refresh_debt(chat_id, evidence=evidence)
    out["compacts"] = {"covered": debt["covered"],
                       "presentable": debt["presentable"],
                       "needs_refresh": debt["needs_refresh"]}
    return out


def status() -> dict:
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        return forks_inspect.status(store)
    streams = []
    for p in sorted(STATE_DIR.glob("*.json")) if STATE_DIR.exists() else []:
        if p.name in ("formation.json", "formation.request.json"):
            continue
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
            streams.append(_state_status(st.get("chat_id") or p.stem, state=st))
        except Exception:
            continue
    events = iter_events()
    return {"events": len(events), "streams": streams,
            "compacts": len(list(COMPACTS_DIR.glob("*/*.md"))) if COMPACTS_DIR.exists() else 0,
            "episodes": len(list(EPISODES_DIR.glob("*/*.md"))) if EPISODES_DIR.exists() else 0,
            "hot_lo": HOT_LO, "hot_hi": HOT_HI, "token_cap": HOT_TOKEN_CAP}


def _cli() -> None:
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "bootstrap":
        print(json.dumps(bootstrap_all(), ensure_ascii=False, indent=2))
    elif cmd == "rebuild":
        chats = sys.argv[2:] or [x.get("chat_id") for x in status().get("streams", [])]
        print(json.dumps([stream_status(c) if rebuild_state(c) else {} for c in chats],
                         ensure_ascii=False, indent=2))
    elif cmd == "compact":
        if len(sys.argv) < 3:
            raise SystemExit("usage: python -m memory_life compact <chat_id> [--force]")
        print(json.dumps(compact_if_due(sys.argv[2], force="--force" in sys.argv),
                         ensure_ascii=False, indent=2))
    elif cmd == "refresh":
        if len(sys.argv) < 3:
            raise SystemExit(
                "usage: python -m memory_life refresh <chat_id> [compact_id] [--chunks N]")
        args = list(sys.argv[3:])
        chunks = 1
        if "--chunks" in args:
            index = args.index("--chunks")
            if index + 1 >= len(args):
                raise SystemExit("--chunks requires an integer")
            try:
                chunks = int(args[index + 1])
            except ValueError as exc:
                raise SystemExit("--chunks requires an integer") from exc
            del args[index:index + 2]
        if len(args) > 1 or any(arg.startswith("--") for arg in args):
            raise SystemExit(
                "usage: python -m memory_life refresh <chat_id> [compact_id] [--chunks N]")
        print(json.dumps(refresh_compacts(sys.argv[2], args[0] if args else None,
                                          max_chunks=chunks),
                         ensure_ascii=False, indent=2))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _cli()



# ── 25.09: её руки на своих свёртках — list / read / rewrite / refold ────────────────────
#
# Свёртка — её слово: переписать можно любую, на месте и под тем же id. Шапка (источники,
# границы, ярус) не трогается, поэтому разрешение принимает переписанную свёртку без
# спора, а родители, ссылающиеся на неё, остаются целыми. Прежний текст уходит в историю
# (`memory/life/compacts/_history/<место>/<id>.<время>.md`) — переписать не значит стереть.
# `refold` — перевыпуск пачкой в фоне её же голосом: те же входы, что у обычной свёртки
# (листья — из текущих событий, ярусы — из детей), результат ложится на место.

def _history_dir():
    return COMPACTS_DIR / "_history"


def _refold_state_path():
    return MEM_DIR / ".state" / "refold.json"


_REFOLD_LOCK = threading.Lock()
_REFOLD: dict = {"running": False, "stop": False}
_SECTION_RE = re.compile(r"(?m)^(?=## )")


def _compact_row(meta: dict, *, recap=None) -> dict:
    if recap is None:
        recap = compact_text(str(meta.get("id") or ""), meta.get("chat_id"))  # уже «Суть»
    return {
        "id": str(meta.get("id") or ""), "chat_id": str(meta.get("chat_id") or ""),
        "tier": int(meta.get("tier") or 1), "depth": int(meta.get("depth") or 1),
        "first_ts": str(meta.get("first_ts") or ""), "last_ts": str(meta.get("last_ts") or ""),
        "events": int(meta.get("event_count") or 0), "degraded": bool(meta.get("degraded")),
        "legacy": bool(meta.get("legacy")), "chars": len(recap),
        "head": " ".join(recap.split())[:160],
    }


def _place_compacts(chat_id: str | int | None, evidence: dict) -> list[dict]:
    compacts = evidence.get("compacts") or {}
    if chat_id is None or str(chat_id) == "all":
        rows = list(compacts.values())
    else:
        place = str(place_key(chat_id))
        rows = [meta for meta in compacts.values()
                if memory_provenance.same_conversation(meta.get("chat_id"), place,
                                                       evidence.get("places"))]
    rows.sort(key=lambda m: (int(m.get("tier") or 1), str(m.get("first_ts") or ""),
                             str(m.get("id") or "")))
    return rows


def list_compacts(chat_id: str | int | None, *, tier: int | None = None, limit: int = 20,
                  since: str = "") -> list[dict]:
    """Свёртки места (или все при chat_id=all): ярус, обхват, первые слова сути."""
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        return forks_inspect.listing(store, chat_id, tier, since, limit)
    evidence = memory_provenance.claim_evidence_index(MEM_DIR)
    rows = _place_compacts(chat_id, evidence)
    if tier is not None:
        rows = [m for m in rows if int(m.get("tier") or 1) == int(tier)]
    if since:
        rows = [m for m in rows if str(m.get("last_ts") or "") >= str(since)]
    rows.sort(key=lambda m: (str(m.get("first_ts") or ""), str(m.get("id") or "")))
    if limit and limit > 0:
        rows = rows[-int(limit):]
    return [_compact_row(meta) for meta in rows]


def read_compact(compact_id: str, chat_id: str | int | None = None) -> dict:
    """Одна свёртка целиком: шапка, суть и полный текст файла."""
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        row = forks_inspect.read(store, compact_id, chat_id)
        if not row:
            return {"ok": False, "reason": "unknown_compact"}
        meta, text, current, archive_only = row
        recap = _compact_recap(text)
        return dict(ok=True, meta=dict(_compact_row(meta, recap=recap), presentable=current, archive_only=archive_only),
                    recap=recap, open_threads=_compact_section(text, "Открытые нити"), text=text)
    candidates = _compact_candidates(compact_id, chat_id, full_text=True)
    if len(candidates) != 1:
        return {"ok": False, "reason": "unknown_compact"}
    meta, text = candidates[0]
    return {"ok": True, "meta": _compact_row(meta), "recap": _compact_recap(text),
            "open_threads": _compact_section(text, "Открытые нити"), "text": text}


def _replace_recap(text: str, summary: str, open_threads: list[str] | None) -> str:
    """Тот же файл с новой «Сутью» (и, если даны, новыми «Открытыми нитями»); остальное — как было."""
    chunks = _SECTION_RE.split(text)
    head, sections = chunks[0], chunks[1:]
    out: list[str] = []
    seen_recap = seen_threads = False
    threads_block = None
    if open_threads is not None:
        rows = [str(x).strip() for x in open_threads if str(x).strip()]
        threads_block = ("## Открытые нити\n" + "\n".join(f"- {x}" for x in rows) + "\n\n") if rows else ""
    for section in sections:
        title = section.split("\n", 1)[0].strip()
        if title == "## Суть":
            out.append("## Суть\n" + summary.strip() + "\n\n")
            seen_recap = True
            if threads_block is not None and not seen_threads:
                if threads_block:
                    out.append(threads_block)
                seen_threads = True
            continue
        if title == "## Открытые нити":
            if threads_block is None:
                out.append(section if section.endswith("\n") else section + "\n")
            seen_threads = True
            continue
        out.append(section if section.endswith("\n\n") else section.rstrip("\n") + "\n\n")
    if not seen_recap:
        raise ValueError("compact without recap section")
    body = head + "".join(out)
    return body.rstrip() + "\n"


def rewrite_compact_text(compact_id: str, summary: str, *, chat_id: str | int | None = None,
                         open_threads: list[str] | None = None, why: str = "her_word") -> dict:
    """Переписать суть свёртки на месте: тот же id, та же шапка, прежний текст — в историю."""
    store = forks_runtime.active()
    summary = str(summary or "").strip()
    if re.search(r"^## ", summary, re.M):
        return {"ok": False, "reason": "recap_h2_reserved_use_h3"}
    if not summary:
        return {"ok": False, "reason": "empty_summary"}
    with contextlib.ExitStack() as stack:
        # Read under the writer's lock: a competing rewrite must save the
        # immediately preceding version, not the one seen before waiting.
        if store is not None:
            import forks_inspect
            row = stack.enter_context(forks_inspect.source(store, compact_id, chat_id, rewrite=True))
            if not row:
                return {"ok": False, "reason": "unknown_compact"}
            meta, old_text, _, archive_only = row
            if archive_only:
                return {'ok': False, 'reason': 'legacy_archive_only'}
            place = store.resolve(meta['chat_id'])
        else:
            candidates = _compact_candidates(compact_id, chat_id)
            if len(candidates) != 1:
                return {"ok": False, "reason": "unknown_compact"}
            meta, _ = candidates[0]
            stack.enter_context(_state_write_guard(place_key(meta['chat_id'])))
            stack.enter_context(_WRITE_LOCK)
            try:
                old_text = (BASE / meta['path']).read_bytes().decode('utf-8')
            except (OSError, ValueError):
                return {"ok": False, "reason": "compact_unreadable"}
        chat = meta['chat_id']
        path = BASE / meta['path']
        stamp = _utc_iso().replace("-", "").replace(":", "")
        history = _history_dir() / _safe(chat) / f"{compact_id}.{stamp}.md"
        try:
            new_text = _replace_recap(old_text, summary, open_threads)
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_bytes(old_text.encode("utf-8"))
        tmp = path.with_suffix(".md.tmp")
        tmp.write_bytes(new_text.encode("utf-8"))
        if store is None:
            tmp.replace(path)
        else:
            candidate, recap = _read_compact_candidate(path, chat, staged_at=tmp)
            if candidate != meta or recap != summary:
                tmp.unlink()
                return {'ok': False, 'reason': 'header_changed'}
            store.replace_recap(place, meta, path, tmp)
        if store is None:
            fresh_meta, fresh_recap = _read_compact_candidate(path, chat)
        if store is None and (not fresh_meta or fresh_meta != meta or fresh_recap != summary):
            # Шапка обязана остаться прежней байт в байт — иначе откат, свёртка не меняется.
            path.write_bytes(old_text.encode("utf-8"))
            return {"ok": False, "reason": "header_changed"}
        history_rel = history.relative_to(BASE).as_posix()
        append_event(
            "memory_compact", chat_id=chat,
            text=f"Свёртка {compact_id} переписана своими словами ({why}); {len(summary)} знаков",
            source="memory_life", refs=[str(compact_id)],
            meta={"compact_id": str(compact_id), "tier": int(meta.get("tier") or 1),
                  "rewritten": True, "why": why, "history": history_rel})
    return {"ok": True, "id": str(compact_id), "chat_id": chat, "chars": len(summary),
            "history": history_rel}


def refold_plan(chat_id: str | int | None = "all", *, tier: int | None = None,
                since: str = "", limit: int = 0) -> list[tuple[str, str]]:
    """Что перевыпускать: листья раньше родителей, старое раньше нового. Без записи."""
    store = forks_runtime.active()
    if store is not None:
        import forks_inspect
        return forks_inspect.refold_plan(store, chat_id, tier, since, limit)
    evidence = memory_provenance.claim_evidence_index(MEM_DIR)
    rows = _place_compacts(chat_id, evidence)
    plan: list[tuple[str, str]] = []
    for meta in rows:
        if meta.get("legacy"):
            continue
        if not (meta.get("source_event_ids") or meta.get("source_compact_ids")):
            continue
        if tier is not None and int(meta.get("tier") or 1) != int(tier):
            continue
        if since and str(meta.get("last_ts") or "") < str(since):
            continue
        plan.append((str(meta.get("chat_id") or ""), str(meta.get("id") or "")))
    if limit and limit > 0:
        plan = plan[:int(limit)]
    return plan


def refold_one(chat_id: str | int, compact_id: str) -> dict:
    """Перевыпустить одну свёртку её голосом на месте: те же входы, что у обычной свёртки."""
    return {"ok": False, "reason": "acting_author_required"}


def _save_refold_state() -> None:
    try:
        state_path = _refold_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_REFOLD, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(state_path)
    except OSError:
        log.debug("refold: состояние не записалось", exc_info=True)


def refold_status() -> dict:
    with _REFOLD_LOCK:
        return dict(_REFOLD)


def refold_stop() -> dict:
    with _REFOLD_LOCK:
        if not _REFOLD.get("running"):
            return {"ok": True, "running": False}
        _REFOLD["stop"] = True
        _save_refold_state()
        return {"ok": True, "running": True, "stopping": True}


def _refold_worker(plan: list[tuple[str, str]], pause_sec: float) -> None:
    for chat, cid in plan:
        if _REFOLD.get("stop"):
            break
        try:
            out = refold_one(chat, cid)
        except Exception as exc:
            log.exception("refold %s: не вышло", cid)
            out = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}
        with _REFOLD_LOCK:
            if out.get("ok"):
                _REFOLD["done"] = int(_REFOLD.get("done") or 0) + 1
            elif out.get("reason") in ("sources_not_current", "no_sources", "sources_missing"):
                _REFOLD["skipped"] = int(_REFOLD.get("skipped") or 0) + 1
            else:
                _REFOLD["failed"] = int(_REFOLD.get("failed") or 0) + 1
            _REFOLD["last"] = {"id": cid, "chat_id": chat, **{k: out.get(k) for k in ("ok", "reason")}}
            _save_refold_state()
        if pause_sec > 0:
            time.sleep(pause_sec)
    with _REFOLD_LOCK:
        _REFOLD["running"] = False
        _REFOLD["finished_at"] = _utc_iso()
        _save_refold_state()


def refold_start(chat_id: str | int | None = "all", *, tier: int | None = None, since: str = "",
                 limit: int = 0, pause_sec: float = 2.0) -> dict:
    """Запустить перевыпуск пачкой в фоне. Один перевыпуск за раз; стоп — refold_stop()."""
    with _REFOLD_LOCK:
        if _REFOLD.get("running"):
            return {"ok": False, "reason": "already_running", **_REFOLD}
        plan = refold_plan(chat_id, tier=tier, since=since, limit=limit)
        _REFOLD.clear()
        _REFOLD.update({
            "running": bool(plan), "stop": False, "planned": len(plan), "done": 0,
            "skipped": 0, "failed": 0, "started_at": _utc_iso(), "finished_at": "",
            "scope": {"place": str(chat_id), "tier": tier, "since": since, "limit": limit},
            "last": None,
        })
        _save_refold_state()
        if not plan:
            return {"ok": True, "planned": 0}
        threading.Thread(target=_refold_worker, args=(plan, float(pause_sec)),
                         name="praxis-refold", daemon=True).start()
    return {"ok": True, "planned": len(plan), "first": plan[0][1], "last": plan[-1][1]}


def _prefix_conflict(inputs: list[dict], provable: list[dict]) -> dict | None:
    """Сверка результата модели с живым кольцом по ИДЕНТИЧНОСТИ строк, не позиции.

    Прежняя сверка сравнивала позиционные срезы как полные dict-и — и любое
    событие с ts ВНУТРИ префикса (бэклог, перенос времени, ревизия) сдвигало
    позиции при целых источниках: модельный вызов на десятки секунд выбрасывался
    целиком, а владельцу выставлялась расписка «нажми ещё раз» (10.10, место
    <private-root-room>: HTTP 200 в 15:32:01 → state_changed в 15:32:52). Идентичность
    строки — id + суть сказанного (line, direction); метадаты (tokens, observed_at,
    salience-обогащение) и хвост кольца доказательством конфликта не являются.

    None — конфликта нет, результат можно применять. Dict с `kind` — конфликт:
    `gone` (источник исчез из кольца: правка/удаление/конкурирующая свёртка),
    `changed` (содержимое строки изменилось), `reordered` (источники живы, но
    лента больше не читает их в том порядке, каком их видела модель).
    """
    live = {str(r.get("id")): r for r in provable}
    seen: set[str] = set()
    order: list[str] = []
    for row in inputs:
        rid = str(row.get("id"))
        fresh = live.get(rid)
        if fresh is None:
            return {"kind": "gone", "id": rid}
        if (str(row.get("line") or "") != str(fresh.get("line") or "")
                or str(row.get("direction") or "") != str(fresh.get("direction") or "")):
            return {"kind": "changed", "id": rid}
        seen.add(rid)
        order.append(rid)
    tape_order = [str(r.get("id")) for r in provable if str(r.get("id")) in seen]
    if tape_order != order:
        return {"kind": "reordered", "id": order[0] if order else ""}
    return None

def _latest_frontier_compact(candidates: Iterable[dict]) -> dict | None:
    return max(candidates, default=None,
               key=lambda item: (_epoch(item.get("last_ts") or item.get("created_at")),
                                 str(item.get("id") or "")))



def _previous_compact_for_fold(chat: str, state: dict, *, accepting_offer: bool,
                               evidence: dict | None = None) -> dict | None:
    meta = _latest_frontier_compact(state.get("frontier") or ())
    if meta is None:
        if accepting_offer:
            # Preserve the stale-offer refusal, but never promote a historical
            # artifact (or an invalid graph) to a current rolling source.
            coverage, _ = _canonical_compact_graph(chat, presentable=False)
            consumed = {cid for item, _ in coverage.values() for cid in item["source_compact_ids"]}
            stale = _latest_frontier_compact(item for cid, (item, _) in coverage.items()
                                            if cid not in consumed)
            if stale:
                return {"id": stale["id"], "error": "previous_compact_needs_refresh"}
        return None
    compact_id = str(meta["id"])
    read = read_compact(compact_id, chat)
    if not read.get("ok"):
        return {"id": compact_id, "error": "previous_compact_unavailable"}
    if evidence is None:
        evidence = memory_provenance.claim_evidence_index(MEM_DIR)
    resolved = memory_provenance.compact_evidence(compact_id, evidence)
    if not resolved.get("valid"):
        return {"id": compact_id, "error": "previous_compact_needs_refresh"}
    return {
        "id": compact_id,
        "recap": read["recap"],
        "open_threads": read["open_threads"],
        "sha256": hashlib.sha256(read["text"].encode("utf-8")).hexdigest(),
        "event_count": len(resolved.get("leaves") or []),
        "first_ts": resolved.get("first_ts") or "",
        "last_ts": resolved.get("last_ts") or "",
        "tier": int(meta.get("tier") or 1),
        "depth": int(meta.get("depth") or 1),
        "continued": bool(meta.get("continued")),
    }


def _save_fold_selection(payload: dict) -> str:
    """Under the place guard. A draft is not coverage; it can be prepared again."""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    selection = hashlib.sha256(raw).hexdigest()
    path = STATE_DIR / "authored" / (selection + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_bytes() != raw:
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(path)
    return selection


_GROUP_KEY = re.compile(r"-[1-9][0-9]*(?:__topic__[1-9][0-9]{0,18})?")
# Installed by the active Desktop transport. Acquire this *before* state:
# archive writers also hold Rooms._record_lock while projecting to life.
botapi_archive_guard = None


def group_compact_scope(wake: str, *, botapi_account=None):
    """The wake can be narrower than its historical, append-only place binding."""
    import telegram_routes as routes
    peer, topic = routes.room_of(wake), routes.topic_of(wake)
    scope = routes.read_scope(peer, topic)

    def includes(origin, mid):
        if botapi_account is not None:
            # Desk archives use actual topic keys, not inferred reply branches.
            # UNKNOWN is not authority to merge siblings from an old binding.
            return (routes.room_of(origin) == peer and
                    (origin == wake or routes.topic_of(origin) in (scope.members or ())))
        return (routes.room_of(origin) == peer and
                (scope.whole_room or origin == wake or (topic == mid and mid is not None)
                 or routes.topic_of(origin) in (scope.members or ())))

    return scope, includes


def _botapi_ids(wake, account, revisions, evidence, includes, *, fold=False):
    """Join the peer's flat archive to immutable life identities under the Desk guard.

    A deletion or pending correction can precede the life append. A source number
    alone, even with identical text, does not prove account, author or revision.
    """
    if (not isinstance(account, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', account)
            or not isinstance(revisions, dict) or not isinstance(revisions.get('owner_id'), str)
            or not isinstance(revisions.get('blocked'), (set, frozenset))):
        raise ValueError('botapi_scope_unavailable')
    peer = wake.partition('__topic__')[0]
    dm = wake.isdecimal()
    belongs = _publication_belongs(place_key(wake))
    archive, seen, notes, deleted = {}, set(), {}, {}
    try:
        paths = list((MEM_DIR / 'groups').iterdir())
    except FileNotFoundError:
        return frozenset()
    for path in paths:
        if (path.suffix != '.jsonl' or not (path.stem == wake if dm else _GROUP_KEY.fullmatch(path.stem))
                or path.stem.partition('__topic__')[0] != peer):
            continue
        if path.is_symlink():
            raise ValueError('botapi_archive_unavailable')
        admitted = (path.stem not in revisions['blocked'] and belongs(path.stem)
                    and includes(path.stem, None))
        with path.open(encoding='utf-8') as stream:
            for raw in stream:
                if not raw.strip():
                    continue
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError('botapi_archive_unavailable')
                if row.get('telegram_account') != account:
                    continue
                native = str(row.get('source_message_id') or '')
                audience = row.get('source_audience')
                valid = not (not admitted or not isinstance(audience, dict) or audience.get('chat') != path.stem
                        or audience.get('is_dm') is not dm
                        or audience.get('owner') is not (dm and wake == revisions['owner_id'])
                        or audience.get('owner_id') != revisions['owner_id'])
                if dm and row.get('source') == 'window' and native:
                    if (not valid or native in notes or row.get('deleted') or row.get('system')
                            or row.get('edited') or type(row.get('outgoing')) is not bool
                            or not isinstance(row.get('text'), str)):
                        notes[native] = None
                    else:
                        notes[native] = (row.get('sender_name') or '?', 'out' if row['outgoing'] else 'in',
                                         row['text'] if row['outgoing'] else row['text'].strip())
                    continue
                if row.get('source') != 'botapi' or not re.fullmatch(r'[1-9][0-9]*', native):
                    continue
                if native in seen:
                    archive.pop(native, None)  # ambiguous even across topic paths
                    deleted.pop(native, None)
                    continue
                seen.add(native)
                if not valid:
                    continue
                rev, pending = revisions.get(native, (0, 0))
                if fold and row.get('deleted') and not pending and rev < 0:
                    deleted[native] = path.stem
                if (pending or rev < 0 or rev != row.get('revision', 0)
                        or bool(rev) != bool(row.get('edited')) or row.get('deleted')
                        or row.get('system')
                        or type(row.get('outgoing')) is not bool or type(row.get('text')) is not str):
                    continue
                sender = row.get('sender_name') or '?'
                line = row['text'] if row['outgoing'] else (row['text'] if dm else f"{sender}: {row['text']}").strip()
                sid = f'{native}:edit:{rev}' if rev else native
                archive[native] = (path.stem, sid, sender, 'out' if row['outgoing'] else 'in', line)
    # Only the ordinary evidence reader has a per-peer shortlist. Publication
    # and explicit proofs use the full election. Neither list authorizes display.
    current = evidence['current_event_ids']
    by_peer = evidence.get('_botapi_by_peer')
    scope = f'botapi:{account}:{peer}'
    candidates = current if by_peer is None or notes else by_peer.get(scope, ())
    allowed = set()
    if fold and deleted:
        # A confirmed tombstone is not searchable speech. The edition mirror
        # therefore removes it from ordinary evidence, even though its exact
        # canonical election is retained in the per-peer shortlist. Only the
        # fold graph may use the fact of removal, never the old message text.
        for eid in (by_peer.get(scope, ()) if by_peer is not None else current):
            event = evidence['events'][eid]
            revision = memory_provenance.telegram_revision(event)
            if (revision and revision[1] == 'delete' and revision[0][0] == scope
                    and deleted.get(str(revision[0][1])) == event['chat_id']
                    and event['text'] == '[deleted]' and event['actor'] == 'Telegram'):
                allowed.add(eid)
    for eid in candidates:
        if eid not in current:
            continue
        event = evidence['events'][eid]
        meta = event.get('meta') or {}
        if (dm and event.get('source') == 'window' and event.get('chat_id') == wake
                and meta.get('telegram_account') == account and meta.get('is_dm') is True
                and notes.get(event.get('source_id')) == (event['actor'], event['direction'], event['text'])):
            allowed.add(eid)
            continue
        if event.get('source') != 'botapi' or (event.get('meta') or {}).get('is_dm') is not dm:
            continue
        key = memory_provenance.telegram_message_key(event)
        if key and key[0] == scope and archive.get(str(key[1])) == (
                event['chat_id'], event['source_id'], event['actor'], event['direction'], event['text']):
            allowed.add(eid)
    return frozenset(allowed)


def _group_rows(hot, lineage, includes) -> dict[int, dict]:
    """Native numbers are addresses only when the current Telegram lineage proves them."""
    numbered = {}
    for row in hot:
        if row.get("unprovable") or row.get("state_residual"):
            continue
        head = str(row.get("source_id") or "").partition(":")[0]
        if not head.isdecimal():
            continue
        mid = int(head)
        if mid > 0 and row.get("id") in lineage.get(mid, ()) and includes(row.get("chat"), mid):
            numbered[mid] = row
    return dict(sorted(numbered.items()))


def group_compact_rows(chat_id: str | int, snapshot: dict, *, lineage=None,
                       botapi_account=None, revisions=None) -> dict[int, dict]:
    """Current fold candidates on the already-read epoch; never scan life again per turn.

    A whole-room tape can include another canonical place. Reading that place
    does not entitle a write to cover it. Prepare/write also prove peer-wide
    freshness, including any later revisions outside this tape.
    """
    wake = str(chat_id)
    if not _GROUP_KEY.fullmatch(wake):
        return {}
    hot = snapshot["hot"]
    if snapshot.get("shared_room"):
        belongs = _publication_belongs(snapshot["place"])
        hot = [row for row in hot if belongs(row.get("chat"))]
    _, includes = group_compact_scope(wake, botapi_account=botapi_account)
    if botapi_account is not None:
        if snapshot.get('botapi_origin') != (wake, botapi_account):
            return {}
        allowed = set(snapshot['botapi_event_ids'])
        lineage = {}
        for row in hot:
            if row.get('id') in allowed and not row.get('state_residual'):
                mid = int(row['source_id'].partition(':')[0])
                lineage.setdefault(mid, []).append(row['id'])
    elif lineage is None:
        lineage = {}
        current = set(snapshot["current_event_ids"])
        telegram_rows = snapshot.get('telegram_rows')
        if telegram_rows is None:
            telegram_rows = epoch_telegram_rows(snapshot['events'], wake.partition('__topic__')[0])
        for mid, eid, _, _ in telegram_rows:
            if eid in current:
                lineage.setdefault(mid, []).append(eid)
    return _group_rows(hot, lineage, includes)


def _group_fold_view(wake: str, state: dict, evidence: dict, *, botapi_account=None,
                     revisions=None) -> tuple[dict, list, tuple]:
    """Re-elect the exact range and its scoped predecessor from one proof."""
    import forks_file_view
    pins = {} if botapi_account is not None else forks_file_view.for_peer(wake.partition('__topic__')[0])
    held = {mid for mid, pin in pins.items() if pin.disputed}
    scope, includes = group_compact_scope(wake, botapi_account=botapi_account)
    peer = wake.partition('__topic__')[0]
    if botapi_account is not None:
        allowed = _botapi_ids(wake, botapi_account, revisions, evidence, includes)
        peer = f'botapi:{botapi_account}:{peer}'
    else:
        allowed = evidence['current_event_ids']
    lineage = {}
    for row in state["hot"]:
        eid = row.get("id")
        if eid in allowed:
            key = memory_provenance.telegram_message_key(evidence["events"][eid])
            if key and key[0] == peer:
                lineage.setdefault(key[1], []).append(eid)
    # A later forum split does not rewrite old bindings. A mixed predecessor
    # remains intact on its own branch, not rolled into a different topic.
    def in_scope(eid):
        event = evidence['events'][eid]
        key = memory_provenance.telegram_message_key(event)
        return eid in allowed and key and key[0] == peer and includes(event['chat_id'], key[1])

    frontier = []
    for meta in state["frontier"]:
        resolved = memory_provenance.compact_evidence(meta["id"], evidence)
        if held and any((memory_provenance.telegram_message_key(evidence['events'][eid]) or (None, None))[1] in held
                        for eid in resolved.get('leaves', ())):
            continue
        if resolved.get('valid') and all(map(in_scope, resolved['leaves'])):
            frontier.append(meta)
    rows = _group_rows(state["hot"], lineage, includes)
    for mid in held:
        rows.pop(mid, None)
    return rows, frontier, scope


def _group_refusal(reason, **facts):
    return {"ok": False, "reason": reason, "error": reason, **facts}


@contextlib.contextmanager
def _group_archive(wake, account):
    if account is None:
        yield None
        return
    with contextlib.ExitStack() as stack:
        try:
            if (not isinstance(account, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', account)
                    or botapi_archive_guard is None):
                raise ValueError('botapi_scope_unavailable')
            revisions = stack.enter_context(botapi_archive_guard(account, wake))
        except (ValueError, OSError):
            revisions = None
        yield revisions


def group_compact_prepare(place: str | int, from_id: int, to_id: int, *, botapi_account=None) -> dict:
    """Read the inclusive native-ID interval, with no count, size or pressure cut.

    Gaps and non-prefix ranges are legal. Only the explicitly listed, current
    canonical event IDs can leave hot memory. The wake's key is part of the draft.
    """
    wake = str(place)
    if not _GROUP_KEY.fullmatch(wake):
        return _group_refusal("group_place_required")
    if type(from_id) is not int or type(to_id) is not int or not 0 < from_id <= to_id:
        return _group_refusal("invalid_message_range")
    chat = str(place_key(wake))
    store = forks_runtime.active()
    with _group_archive(wake, botapi_account) as revisions, _state_write_guard(chat), _writer_guard():
        if botapi_account is not None and not isinstance(revisions, dict):
            return _group_refusal('botapi_scope_unavailable')
        if store is None:
            evidence = memory_provenance.claim_evidence_index(MEM_DIR)
            state = _rebuild_state_locked(chat, persist=False, evidence=evidence, draft=True)
            try:
                rows, frontier, _ = _group_fold_view(wake, state, evidence,
                                                    botapi_account=botapi_account, revisions=revisions)
            except (OSError, ValueError):
                return _group_refusal('compact_evidence_unavailable')
        else:
            import forks_compact
            with store.lock:
                store.check(wake)
                rows, previous, _, _ = forks_compact.view(
                    store, wake, chat, botapi_account=botapi_account, revisions=revisions)
        if from_id not in rows or to_id not in rows:
            candidates = [mid for mid in rows if from_id <= mid <= to_id]
            return _group_refusal("range_endpoint_unavailable", total=len(rows),
                                  available_within=[candidates[0], candidates[-1]] if candidates else [],
                                  available_overall=[min(rows), max(rows)] if rows else [],
                                  missing=sorted({from_id, to_id}.difference(rows)))
        selected = [(mid, row) for mid, row in rows.items() if from_id <= mid <= to_id]
        if store is None:
            previous = _previous_compact_for_fold(chat, {"frontier": frontier},
                                                  accepting_offer=False, evidence=evidence)
        if previous and previous.get("error"):
            return _group_refusal(previous["error"], previous_compact_id=previous["id"])
        payload = {"place": chat, "group_wake": wake, "botapi_account": botapi_account,
                   "kind": "hot", "from_id": from_id,
                   "to_id": to_id, "inputs": [row for _, row in selected], "tier": 1,
                   "depth": 1, "continued": True, "previous_compact": previous}
        if store is not None:
            payload["projection"] = store.incarnation
        messages = [{"id": mid, "event_id": row["id"], "source_id": row["source_id"],
                     "chat": row["chat"], "ts": row["ts"], "actor": row["actor"],
                     "direction": row["direction"], "line": row["line"]} for mid, row in selected]
        return {"ok": True, "snapshot": _save_fold_selection(payload), "place": chat,
                "from_id": from_id, "to_id": to_id, "previous": previous, "messages": messages,
                "total": len(rows), "count": len(selected), "remaining": len(rows) - len(selected)}


def group_compact_write(place: str | int, snapshot: str, text: str, *, botapi_account=None) -> dict:
    """Publish only a draft for this wake. Never turn a stale draft into a fresh plan."""
    if not _GROUP_KEY.fullmatch(str(place)):
        return _group_refusal("group_place_required")
    if not isinstance(snapshot, str) or not isinstance(text, str):
        return _group_refusal("text_and_selection_required")
    with _group_archive(str(place), botapi_account) as revisions:
        if botapi_account is not None and not isinstance(revisions, dict):
            return _group_refusal('botapi_scope_unavailable', folded=0, retained_text=text)
        result = _apply_selected_fold(place, snapshot, text, group_range=True,
                                      botapi_account=botapi_account, revisions=revisions)
    if not result.get("ok"):
        result["error"] = result["reason"]
    return result


_UNSCOPED_FOLD = object()


@contextlib.contextmanager
def _file_author_guard(chat_id, place, *, group_range=False):
    """The file planner merges a whole place, unlike SQL's scoped Author.

    Do not let a previous bot's recap become a predecessor for a different
    account, or cover a row that the active mirror cannot display. Explicit
    group ranges already hold the archive lock and re-elect their own scope.
    """
    import forks_service
    wake = str(chat_id)
    check = (not group_range and (wake.isdecimal() or _GROUP_KEY.fullmatch(wake))
             and (botapi_archive_guard is not None or forks_service._mode(MEM_DIR) == 'legacy'))
    account = forks_service._BOUND_ACCOUNT if check else None
    with _group_archive(wake, account) as revisions, _state_write_guard(place), _WRITE_LOCK:
        if check:
            rows = iter_events(chat_id=place, kinds={'conversation_message'}, strict=True)
            if any(r.get('source') == 'botapi' or (r.get('meta') or {}).get('telegram_account') for r in rows):
                if not account or revisions is None:
                    yield _UNSCOPED_FOLD
                    return
                current = {r['id']: r for r in memory_provenance.current_conversation_events(rows)}
                includes = ((lambda origin, mid: origin == wake) if wake.isdecimal() else
                            group_compact_scope(wake, botapi_account=account)[1])
                allowed = _botapi_ids(wake, account, revisions,
                                      dict(events=current, current_event_ids=current.keys()), includes, fold=True)
                if current.keys() != allowed:
                    yield _UNSCOPED_FOLD
                    return
        yield None


@contextlib.contextmanager
def _author_guard(chat_id, place):
    store = forks_runtime.active()
    if store is None:
        with _file_author_guard(chat_id, place) as admission:
            yield admission
        return
    import forks_botapi
    import forks_service
    import forks_inspect
    from forks_author import Author
    # Never enter Rooms under either writer lock, even on refresh. Recheck
    # presence after admission so the first append cannot race an unscoped cut.
    with store.lock:
        account = forks_service._BOUND_ACCOUNT if forks_botapi.present(store.db, place) else None
    with _group_archive(str(chat_id), account) as revisions, _state_write_guard(place):
        with forks_inspect.cut(store, chat_id):
            yield Author(store, chat_id, place, account=account, revisions=revisions)


@frame_language.pinned
def prepare_authored_fold(chat_id: str | int, *, limit: int = 50, compact_id: str = "",
                          source_kind: str = "auto", budget_chars: int = 48000,
                          view_chars: int | None = None) -> dict:
    """Expose complete sources, never generate a recap.

    Explicit hot mode bypasses refresh debt and the legacy helper planner, not
    source/conflict checks. Auto puts physical hard hot pressure before historical
    refresh; an explicit compact_id retains its exact target. Larger batches are
    opt-in; existing defaults stay put. Offer mode remeasures the current hot prefix
    against the offered keep target. A rolling fold budgets the complete linked
    predecessor and includes at least one new source; for tiers the minimum is two.
    These minima may exceed the hint, never be clipped. With a tool view limit,
    rolling refuses without a selection if even that minimum cannot fit.
    Predecessor files stay unchanged as history.
    """
    if source_kind not in {"auto", "hot", "offer"}:
        return {"ok": False, "reason": "invalid_source_kind", "sources": []}
    if source_kind == "hot" and compact_id:
        return {"ok": False, "reason": "hot_conflicts_with_compact_id", "sources": []}
    if source_kind == "offer" and compact_id:
        return {"ok": False, "reason": "offer_conflicts_with_compact_id", "sources": []}
    budget = max(1, min(96000, int(budget_chars)))
    chat = str(adopt_place(chat_id))
    with _author_guard(chat_id, chat) as author:
        if author is _UNSCOPED_FOLD:
            return _group_refusal('botapi_scope_unavailable', sources=[])
        if source_kind == "offer":
            try:
                offer = _fold_offers_read().get(chat)
            except FoldOffersUnavailable:
                return {"ok": False, "reason": "fold_offers_unavailable", "sources": []}
            if offer is None:
                return {"ok": False, "reason": "no_fold_offer", "sources": []}
        if author:
            physical = author.hot()
            hot = _drop_unprovable_inputs(physical, chat)
        else:
            state = _rebuild_state_locked(chat)
            physical = list(state.get("hot") or [])
            hot = _current_fold_inputs(physical, chat)
        pressure = _fold_pressure(physical, place=chat, tape_chars=tape_chars_for(chat))
        if source_kind == "offer":
            saved_keep = offer.get("keep")
            target_keep = saved_keep if type(saved_keep) is int and saved_keep > 0 else pressure["keep"]
            plan = _plan_authored_hot(hot, pressure, chat, target_keep=target_keep)
            if not plan.get("due") or not int(plan.get("fold") or 0):
                return {"ok": True, "reason": str(plan.get("reason") or "not_due_anymore"),
                        "sources": [], "hot": len(physical), "target_keep": target_keep}
        else:
            target_keep = None
            plan = ({"fold": max(0, len(hot) - 1), "continued": True}
                    if source_kind == "hot" else
                    _plan_authored_hot(hot, pressure, chat))
        kind = "hot"
        rows = hot[:int(plan.get("fold") or 0)]
        hot_first = source_kind == "auto" and pressure["hard"] and not compact_id
        if hot_first and not rows:
            return {"ok": False, "reason": plan["reason"], "sources": [],
                    "hot": len(physical), "pressure": pressure}
        candidate = None
        refresh = {"unresolved_groups": [], "artifact_group": {}}
        if not hot_first and source_kind == "auto":
            refresh = author.refresh(compact_id or None) if author else _refresh_snapshot(chat)
        group = (_refresh_group(refresh, refresh["artifact_group"].get(compact_id, ""))
                 if compact_id else next(iter(refresh.get("unresolved_groups") or []), None))
        if compact_id and not group:
            return {"ok": False, "reason": "no_refresh_group_for_target", "sources": []}
        if group and group.get("target_error") and not hot_first:
            return {"ok": False, "reason": group["target_error"], "sources": []}
        if group and not group.get("target_error") and not hot_first:
            kind = "refresh"
            rows = [row for index, row in enumerate(group["target_rows"])
                    if index not in group["covered_positions"]]
            if not rows and group.get("receipt_complete"):
                return {"ok": True, "reason": "already_refreshed", "sources": [],
                        "hot": len(physical)}
            if not rows and not group.get("receipt_complete"):
                _append_refresh_receipt(chat, group, group["replacement_compact_ids"])
                if author and not author.store.stale_candidate(chat):
                    # No new fold was published to clear the previous hint.
                    # Remeasure independent hot/tier pressure without forcing it.
                    compact_if_due(chat)
                count = len(physical) if author else len(_rebuild_state_locked(chat)["hot"])
                _complete_authored_fold_request(chat, "", 0, count)
                return {"ok": True, "reason": "refresh_reconciled", "sources": [],
                        "hot": count}
        if not rows and source_kind == "auto":
            candidate = author.tier() if author else _tier_fold_candidate(chat, state)
            if candidate:
                kind, rows = "tier", candidate["inputs"]
            else:
                plan = plan_hot_fold(hot, force=True, tape_chars=tape_chars_for(chat), place=chat)
                rows = hot[:int(plan.get("fold") or 0)]
        if not rows:
            return {"ok": True, "reason": "nothing_to_fold", "sources": [], "hot": len(physical),
                    "pressure": pressure}
        previous = None
        if kind == "hot":
            previous = (author.previous(source_kind == "offer") if author else
                        _previous_compact_for_fold(chat, state, accepting_offer=source_kind == "offer"))
        if previous and previous.get("error"):
            return {"ok": False, "reason": previous["error"],
                    "previous_compact_id": previous["id"], "sources": []}
        selected = []
        source_sizes = [len(json.dumps(previous, ensure_ascii=False)) if previous else 0]
        used = source_sizes[0]
        minimum = 2 if candidate else 1
        count_cap = (500 if source_kind == "hot" else len(rows)
                     if source_kind == "offer" and not limit else 100)
        requested = int(limit or (len(rows) if source_kind == "offer" else 50))
        for row in rows[:max(minimum, min(count_cap, requested))]:
            size = len(json.dumps(row, ensure_ascii=False))
            if len(selected) >= minimum and used + size > budget:
                break
            selected.append(row)
            used += size
            source_sizes.append(used)
        payload = {"place": chat, "kind": kind, "inputs": selected,
                   "continued": bool(plan.get("continued") or len(selected) < len(rows)),
                   "tier": 1, "depth": 1}
        if author:
            payload.update(projection=author.store.incarnation, author_wake=author.wake)
        if kind == "refresh":
            payload.update(group_id=group["group_id"], target_ids=group["target_ids"],
                           root_ids=group["root_ids"], stale_ids=group["stale_ids"])
        if candidate:
            chosen = candidate["sources"][:len(selected)]
            if len(chosen) < 2:
                return {"ok": False, "reason": "tier_needs_two_sources", "sources": selected}
            payload.update(tier=candidate["tier"] + 1,
                           depth=max(int(row.get("depth") or candidate["tier"]) for row in chosen) + 1,
                           continued=bool(len(chosen) < len(candidate["sources"]) or
                                          any(row.get("continued") for row in chosen)),
                           sources=chosen)
        if previous:
            payload["previous_compact"] = previous
        # Keep the reading instructions in the start of the inline projection,
        # even if the very first source or the predecessor is larger than it.
        result = {"ok": True, "selection": "0" * 64, "place": chat, "kind": kind,
                  "instruction": frame_language.text('memory.fold.rolling' if previous else 'memory.fold.prepare'),
                  "sources": selected, "shown_complete": True,
                  "source_chars": used, "budget_chars": budget,
                  "over_size_hint": used > budget,
                  "remaining_unselected": len(rows) - len(selected), "hot": len(physical),
                  "pressure": pressure,
                  "selection_cause": ("hard_hot_before_refresh" if hot_first else kind)}
        if kind == "hot":
            result["hot_after_if_no_new_events"] = len(physical) - len(selected)
        if source_kind == "offer":
            result.update(offer_fold=len(rows), target_keep=target_keep,
                          selected_count=len(selected))
        if previous:
            result["previous_compact"] = previous
            if view_chars is not None:
                # Reserve the whole predecessor and at least one new source.
                # The durable tool view measures the serialized response, not
                # only its source fields. The digest placeholder is exact width.
                def use_prefix(count: int) -> int:
                    result.update(sources=selected[:count], source_chars=source_sizes[count],
                                  over_size_hint=source_sizes[count] > budget,
                                  remaining_unselected=len(rows) - count,
                                  hot_after_if_no_new_events=len(physical) - count)
                    if source_kind == "offer":
                        result["selected_count"] = count
                    return len(json.dumps(result, ensure_ascii=False))

                if use_prefix(len(selected)) > view_chars:
                    smallest = use_prefix(1)
                    if smallest > view_chars:
                        return {"ok": False, "reason": "previous_compact_exceeds_tool_view",
                                "previous_compact_id": previous["id"], "sources": [],
                                "source_chars": source_sizes[1], "budget_chars": budget,
                                "required_view_chars": smallest, "view_chars": view_chars}
                    low, high = 1, len(selected)
                    while high - low > 1:
                        middle = (low + high) // 2
                        if use_prefix(middle) <= view_chars:
                            low = middle
                        else:
                            high = middle
                    use_prefix(low)
                    payload.update(inputs=result["sources"], continued=bool(
                        plan.get("continued") or low < len(rows)))
        result["selection"] = _save_fold_selection(payload)
        return result

def prepare_repair_fold(chat_id: str | int, *, budget_chars: int | None = None) -> dict:
    """Maximal complete hot prefix for mechanical availability repair.

    Does not inherit voluntary episode/count pressure or historical refresh work.
    Keeps the latest provable message live and never clips an individual source.
    The ordinary author planner and its thresholds are unchanged.
    """
    chat = str(adopt_place(chat_id))
    budget = PROMPT_BUDGET_CHARS if budget_chars is None else max(1, int(budget_chars))
    with _author_guard(chat_id, chat) as author:
        if author is _UNSCOPED_FOLD:
            return _group_refusal('botapi_scope_unavailable', sources=[])
        if author:
            hot = _drop_unprovable_inputs(author.hot(), chat)
        else:
            state = _rebuild_state_locked(chat)
            hot = _current_fold_inputs(list(state.get("hot") or []), chat)
        selected, used = [], 0
        for row in hot[:-1]:
            size = len(json.dumps(row, ensure_ascii=False))
            if used + size > budget:
                if not selected:
                    return {"ok": False, "reason": "repair_source_exceeds_input_budget",
                            "sources": [], "hot": len(hot), "source_chars": size,
                            "budget_chars": budget}
                break
            selected.append(row)
            used += size
        if not selected:
            return {"ok": True, "reason": "nothing_to_fold", "sources": [], "hot": len(hot)}
        payload = {"place": chat, "kind": "hot", "inputs": selected,
                   "continued": True, "tier": 1, "depth": 1,
                   "purpose": "owner_authorized_availability_repair"}
        if author:
            payload.update(projection=author.store.incarnation, author_wake=author.wake)
        selection = _save_fold_selection(payload)
        return {"ok": True, "selection": selection, "place": chat, "kind": "hot",
                "sources": selected, "shown_complete": True, "source_chars": used,
                "budget_chars": budget, "hot": len(hot),
                "remaining_unselected": len(hot) - len(selected)}


def apply_authored_fold(chat_id: str | int, selection: str, text: str) -> dict:
    """Commit the acting author's text against its exact selected source bytes."""
    return _apply_selected_fold(chat_id, selection, text)


def apply_repair_fold(chat_id: str | int, selection: str, text: str, *,
                      model: str, prompt_sha256: str) -> dict:
    """Owner-authorized mechanical repair, explicitly attributed to a helper model.

    This is not exposed as the voice's authored-fold tool. Raw sources, conflict
    checks and readback are identical; neither identity nor behavioral policy is
    generated here. The attribution lives outside the immutable v1 header schema.
    """
    if not str(model or "").strip() or not re.fullmatch(r"[0-9a-f]{64}", str(prompt_sha256)):
        return {"ok": False, "reason": "repair_provenance_required", "folded": 0}
    provenance = {"author": "maintenance_model", "model": str(model),
                  "prompt_sha256": prompt_sha256, "selection": selection}
    label = str(model).replace("\n", " ").replace("\r", " ")[:200]
    annotated = (f"[Ремонтная свёртка вспомогательной моделью {label}; "
                 "не авторский текст Praxis, первичные события сохранены.]\n\n" + str(text or "").strip())
    if not str(text or "").strip():
        return {"ok": False, "reason": "repair_recap_required", "folded": 0}
    return _apply_selected_fold(chat_id, selection, annotated, provenance=provenance)


def _publication_belongs(place: str):
    """Какому месту принадлежит ключ разговора — тем же правилом, каким собираются его события.

    06.12. Сверка перед публикацией (`memory_provenance.publication_drift`) обязана решить,
    своё изменение или чужое. Правило одно с `iter_events`: журнал свёрток (`places.json`)
    и, для ключей, о которых журнал ещё не знает, реестр маршрутов. -> `belongs(key) -> bool`.
    """
    bound, resolve = _place_read_resolver()
    key = str(place)
    return lambda conversation: (bool(memory_provenance.same_conversation(conversation, key, bound))
                                 or resolve(conversation) == resolve(key))


def _apply_selected_fold(chat_id: str | int, selection: str, text: str, *,
                         provenance: dict | None = None, group_range: bool = False,
                         botapi_account=None, revisions=None) -> dict:
    """Validate and commit one exact source selection; never silently replan."""
    # Only legacy preparation already adopts the place. A failed apply may
    # retain append-only aliases, but never rewrites existing bindings.
    chat = str(place_key(chat_id))
    summary = str(text or "").strip()
    if re.search(r"^## ", summary, re.M):
        return {"ok": False, "reason": "recap_h2_reserved_use_h3", "folded": 0,
                "retained_text": summary}
    if not summary or not re.fullmatch(r"[0-9a-f]{64}", str(selection or "")):
        return {"ok": False, "reason": "text_and_selection_required", "folded": 0}
    path = STATE_DIR / "authored" / (selection + ".json")
    try:
        raw = path.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, ValueError):
        return {"ok": False, "reason": "selection_unavailable", "folded": 0}
    if (not isinstance(payload, dict) or hashlib.sha256(raw.encode("utf-8")).hexdigest() != selection
            or payload.get("place") != chat
            or payload.get('botapi_account') != botapi_account
            or payload.get("group_wake") != (str(chat_id) if group_range else None)):
        return {"ok": False, "reason": "selection_mismatch", "folded": 0}
    store = forks_runtime.active()
    if payload.get('projection') != (store.incarnation if store else None):
        return {"ok": False, "reason": "state_changed", "folded": 0, "retained_text": summary}
    if group_range and store is not None:
        import forks_compact
        return forks_compact.apply(store, str(chat_id), selection, payload, summary, revisions=revisions)
    if store is not None and not group_range:
        import forks_author
        return forks_author.apply(store, str(chat_id), selection, payload, summary, provenance)
    inputs = payload["inputs"]
    ids = [str(row["id"]) for row in inputs]
    with _file_author_guard(chat_id, chat, group_range=group_range) as admission:
        if admission is _UNSCOPED_FOLD:
            return _group_refusal('botapi_scope_unavailable', folded=0, retained_text=summary)
        try:
            scope = dict(place=chat, belongs=_publication_belongs(chat)) if group_range else {}
            evidence, snapshot_stamp = memory_provenance.publication_evidence_index(MEM_DIR, **scope)
            state = _rebuild_state_locked(chat, persist=False, evidence=evidence)
        except memory_provenance.EventJournalError as error:
            return {"ok": False, "reason": "compact_evidence_unavailable", "folded": 0,
                    "evidence_issue": error.issue, "next_step": "memory_check", "retained_text": text}
        except memory_provenance.PublicationEvidenceChanged:
            # Never publish this read. Only a fresh proof can permit a later attempt.
            return {"ok": False, "reason": "compact_evidence_unavailable", "folded": 0,
                    "proof_changed": True, "retained_text": summary}
        except Exception:
            log.warning("нет полного доказательства для новой свёртки %s", chat, exc_info=True)
            return {"ok": False, "reason": "compact_evidence_unavailable", "folded": 0,
                    "retained_text": summary}
        refresh = group = None
        if payload["kind"] == "refresh":
            refresh = _refresh_snapshot(chat, evidence=evidence)
            group = _refresh_group(refresh, payload["group_id"])
            conflict = {"kind": "changed_refresh"}
            if group and group["target_ids"] == payload["target_ids"] and group["root_ids"] == payload["root_ids"]:
                by_id = {str(row["id"]): row for row in group["target_rows"]}
                live = [by_id[rid] for rid in ids if rid in by_id]
                already = set(group["covered_positions"])
                positions = {rid: n for n, rid in enumerate(group["target_ids"])}
                if live == inputs and not any(positions[rid] in already for rid in ids):
                    conflict = None
        elif group_range:
            # A delayed backfill WITHIN the named interval changes the reading.
            # New tail messages only change the remaining count. Include the
            # absence of a predecessor in the comparison (two first drafts).
            try:
                numbered, frontier, read_scope = _group_fold_view(
                    str(chat_id), state, evidence, botapi_account=botapi_account, revisions=revisions)
            except (ValueError, OSError):
                return _group_refusal('compact_evidence_unavailable', folded=0, retained_text=summary)
            live = [row for mid, row in numbered.items()
                    if payload["from_id"] <= mid <= payload["to_id"]]
            conflict = None if live == inputs else {"kind": "changed_range"}
            if not conflict and not payload.get("previous_compact") and frontier:
                conflict = {"kind": "new_predecessor"}
        elif payload["kind"] == "hot":
            live = _current_fold_inputs(list(state.get("hot") or []), chat, evidence=evidence)
            conflict = _prefix_conflict(inputs, live)
        else:
            frontier = {str(row["id"]): row for row in state.get("frontier", [])}
            live = [_frontier_input(frontier[rid], chat) for rid in ids if rid in frontier]
            conflict = None if live == inputs else {"kind": "changed_tier"}
        if conflict:
            return {"ok": False, "reason": "state_changed", "conflict": conflict,
                    "folded": 0, "retained_text": summary}
        previous = payload.get("previous_compact")
        previous_resolution = None
        inherited_open_threads = ""
        if payload["kind"] == "hot" and previous:
            if not isinstance(previous, dict):
                return {"ok": False, "reason": "previous_compact_invalid", "folded": 0,
                        "retained_text": summary}
            previous_id = str(previous.get("id") or "")
            current = read_compact(previous_id, chat)
            if (not current.get("ok")
                    or current["recap"] != previous.get("recap")
                    or current["open_threads"] != previous.get("open_threads")
                    or hashlib.sha256(current["text"].encode("utf-8")).hexdigest()
                    != previous.get("sha256")):
                return {"ok": False, "reason": "previous_compact_changed", "folded": 0,
                        "retained_text": summary, "previous_compact_id": previous_id}
            previous_resolution = memory_provenance.compact_evidence(previous_id, evidence)
            previous_leaves = previous_resolution.get("leaves") or []
            if (not previous_resolution.get("valid")
                    or len(previous_leaves) != int(previous.get("event_count") or 0)
                    or previous.get("first_ts") != previous_resolution.get("first_ts")
                    or previous.get("last_ts") != previous_resolution.get("last_ts")):
                return {"ok": False, "reason": "previous_compact_needs_refresh", "folded": 0,
                        "retained_text": summary, "previous_compact_id": previous_id}
            frontier_tip = _latest_frontier_compact(frontier if group_range else state["frontier"])
            if not frontier_tip or frontier_tip["id"] != previous_id:
                return {"ok": False, "reason": "previous_compact_changed", "folded": 0,
                        "retained_text": summary, "previous_compact_id": previous_id}
            if set(ids) & set(previous_leaves):
                return {"ok": False, "reason": "previous_compact_overlap", "folded": 0,
                        "retained_text": summary, "previous_compact_id": previous_id}
            inherited_open_threads = current["open_threads"]
        origins = {str(row.get("chat_id") or row.get("chat")) for row in inputs
                   if row.get("chat_id") or row.get("chat")}
        additions = {origin: chat for origin in origins
                     if origin != chat and origin not in evidence["places"]}
        result = {"summary": summary, "open_threads": [], "claims": [], "episodes": [], "degraded": False}
        sources = payload.get("sources") or inputs
        if payload["kind"] == "tier":
            first_ts, last_ts = _tier_fold_bounds(sources)
        else:
            times = sorted(str(row.get("ts") or "") for row in sources)
            if previous:
                times += [str(previous_resolution.get("first_ts") or ""),
                          str(previous_resolution.get("last_ts") or "")]
            times = sorted(value for value in times if value)
            first_ts, last_ts = times[0], times[-1]
        tier = int(previous.get("tier") or payload["tier"]) if previous else payload["tier"]
        depth = (int(previous.get("depth") or 1) + 1) if previous else payload["depth"]
        event_count = (len(inputs) + len(previous_resolution.get("leaves") or [])
                       if previous else len(inputs) if payload["kind"] in {"hot", "refresh"} else
                       sum(int(row.get("event_count") or 0) for row in sources))
        try:
            # Same filesystem, outside both canonical glob and direct ID lookup.
            with tempfile.TemporaryDirectory(prefix=".compact-proof-", dir=LIFE_DIR) as private:
                staged = Path(private) / "candidate"
                meta = _write_compact(chat, result, tier=tier, depth=depth,
                                      source_events=ids if payload["kind"] in {"hot", "refresh"} else [],
                                      source_compacts=([str(previous["id"])] if previous else
                                                       ids if payload["kind"] == "tier" else []),
                                      event_count=event_count,
                                      continued=bool(payload["continued"] or
                                                     previous and previous.get("continued")),
                                      first_ts=first_ts, last_ts=last_ts,
                                      source_note=("Mechanical availability repair; not Praxis-authored. "
                                                   + json.dumps(provenance, ensure_ascii=False, sort_keys=True)
                                                   if provenance else ""), staged_at=staged,
                                      inherited_open_threads=inherited_open_threads)
                target = BASE / meta["path"]
                cid = meta["id"]
                parsed, recap = _read_compact_candidate(target, chat, staged_at=staged)
                staged_text = staged.read_bytes().decode("utf-8")
                _, indexed = memory_provenance._compact_file_index(target, MEM_DIR, text=staged_text)
                if (parsed != meta or indexed.get(cid) != meta or recap != summary
                        or _compact_section(staged_text, "Открытые нити") != inherited_open_threads
                        or cid in evidence["compacts"] or cid in evidence["duplicate_compacts"]):
                    raise ValueError("candidate failed canonical readback or collided")
                # Do not share the public resolver memo with a hypothetical candidate.
                overlay = {key: evidence[key] for key in ("events", "current_event_ids")}
                overlay["places"] = {**evidence["places"], **additions}
                overlay["compacts"] = {**evidence["compacts"], cid: meta}
                if (memory_provenance.compact_coverage(cid, overlay).get("valid") is not True
                        or memory_provenance.compact_evidence(cid, overlay).get("valid") is not True):
                    raise ValueError("candidate lacks positive current coverage")
                target.parent.mkdir(parents=True, exist_ok=True)
                # 06.12: перед публикацией сверяются ИСТОЧНИКИ МЕСТА — его события, свёртки и
                # связи. Прежняя сверка отпечатка всей жизни срывала уже доказанную свёртку
                # любого сообщения другой комнаты. Своё изменение по-прежнему останавливает.
                memory_provenance.publication_drift(
                    MEM_DIR, evidence, snapshot_stamp, place=chat,
                    belongs=_publication_belongs(chat))
                # Commit only bindings that the private proof actually used. They
                # must be visible before a reader can see the compact, and no writer
                # may change the scope between this comparison and os.link.
                with _BINDINGS_LOCK:
                    with _bindings_write_lock():
                        _bind_place_locked(chat, additions)
                        expected_places = overlay["places"]
                        actual_places = bindings()
                        expected_scope = memory_provenance.publication_place_scope(expected_places, chat)
                        actual_scope = memory_provenance.publication_place_scope(actual_places, chat)
                        if (expected_scope != actual_scope or any(
                                actual_places.get(key) != expected_places.get(key)
                                for key in expected_scope)):
                            raise ValueError("canonical bindings changed before publication")
                        # Bindings are append-only aliases; a link failure never rewrites their history.
                        if group_range:
                            import telegram_routes
                            with telegram_routes.locked_read_scope(str(chat_id)) as latest:
                                if latest != read_scope:
                                    return _group_refusal('room_scope_changed', folded=0, retained_text=summary)
                                os.link(staged, target)
                        else:
                            os.link(staged, target)
        except memory_provenance.EventJournalError as error:
            return {"ok": False, "reason": "compact_readback_failed", "folded": 0,
                    "evidence_issue": error.issue, "next_step": "memory_check", "retained_text": text}
        except memory_provenance.PublicationEvidenceChanged:
            # A late append requires a fresh proof, never publication on a stale
            # snapshot. Preserve the authored error contract and the model text.
            return {"ok": False, "reason": "compact_readback_failed", "folded": 0,
                    "proof_changed": True, "retained_text": summary}
        except Exception:
            log.warning("новая свёртка %s не опубликована", chat, exc_info=True)
            return {"ok": False, "reason": "compact_readback_failed", "folded": 0,
                    "retained_text": summary}
        if payload["kind"] == "hot":
            # Keep the pre-authored-fold episode artifacts: deterministic gap
            # grouping and verbatim source anchors, never another model's prose.
            # Tiers contain compact IDs, not events; refresh repairs old coverage
            # and must not manufacture duplicate episodes for historical inputs.
            # Telegram numbers restore message order for the author, but an
            # edit timestamp can be much later. Episodes group by event time.
            timeline = sorted(inputs, key=lambda r: r["ts"]) if group_range else inputs
            _write_episodes(chat, meta["id"], timeline, [], payload["continued"])
        if payload["kind"] == "refresh":
            # Existing reader validates exact replacement coverage; old immutable
            # compacts remain as history, never deleted or passed to a helper.
            updated = _refresh_snapshot(chat)
            current = _refresh_group(updated, payload["group_id"])
            if current is None:
                return {"ok": False, "reason": "refresh_group_unavailable", "folded": 0}
            replacements = current["replacement_compact_ids"]
            _append_refresh_receipt(chat, current, replacements)
            state = _rebuild_state_locked(chat)
            _complete_authored_fold_request(chat, meta["id"], len(ids), len(state["hot"]))
            clear_fold_offer(chat)
            return {"ok": True, "folded": len(ids), "compact_id": meta["id"],
                    "path": meta["path"], "source_ids": ids, "recap": summary,
                    "hot": len(state["hot"]), "remaining_count": current["remaining_count"],
                    "surface": "episodic_memory_not_current_tool_history"}
        consumed_ids = set(ids)
        state["hot" if payload["kind"] == "hot" else "frontier"] = [
            row for row in state["hot" if payload["kind"] == "hot" else "frontier"]
            if str(row.get("id")) not in consumed_ids
            or (payload["kind"] == "hot" and row.get("state_residual"))]
        if previous:
            state["frontier"] = [row for row in state["frontier"]
                                 if str(row.get("id") or "") != str(previous["id"])]
        state["frontier"].append(meta)
        append_event("memory_compact", chat_id=chat,
                     text=f"{'Maintenance model' if provenance else 'Author'} → {meta['id']}",
                     source="maintenance_model" if provenance else "acting_agent", refs=ids,
                     meta={"compact_id": meta["id"], "tier": tier, "selection": selection,
                           **({"repair_provenance": provenance} if provenance else {})})
        _save_state(state)
        _complete_authored_fold_request(chat, meta["id"], len(ids), len(state["hot"]))
        if not group_range:
            clear_fold_offer(chat)
        applied = {"ok": True, "folded": len(ids), "compact_id": meta["id"], "path": meta["path"],
                   "source_ids": ids, "hot": len(state["hot"]), "recap": summary,
                   "surface": "episodic_memory_not_current_tool_history"}
        if group_range:
            applied.update(remaining=len(numbered) - len(ids), from_id=payload["from_id"],
                           to_id=payload["to_id"])
        if previous:
            applied.update(merged_compact_id=str(previous["id"]), history_preserved=True)
        return applied
