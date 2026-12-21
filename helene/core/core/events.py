"""PASS 30 Этап 1 — журнал событий: завершение работы возвращается в её петлю.

Схема praxis.event.v1: {schema, id, ts, kind, source, payload, dedup_key}.

Два разных гаранта, две разных механики:
- ЗАПИСЬ (emit) — межпроцессная: пишут и раннер, и детачнутые Forge-процессы
  (воркер сигналит своё завершение сам, из своего процесса). Поэтому O_APPEND +
  ОДНА os.write-строка + fsync (образец run_manager._append_jsonl); никакой
  буферизованной 'a'-записи (антиобразец forge._event). emit никогда не бросает:
  падение журнала не имеет права уронить завершающийся воркер.
- ДОСТАВКА (undelivered/bump_attempts/mark_delivered) — идемпотентная по dedup_key,
  at-least-once с капом. У каждого kind один процесс-потребитель (раннер или mailbot);
  общий state read-modify-write сериализуется межпроцессным замком. Обычный Forge
  проверяет бюджет под замком без списания. Неудачную попытку учитывает после хода.
  До входа в модель он сохраняет владельца каждого события. Неизвестный исход
  удерживает этот ход, а подтверждённая доставка закрывает запись.

Компакт: под тем же замком, что append и state; недоставленные события не выбрасываются.
Ключи delivered живут, пока их событие живо в журнале (иначе чистятся).
"""
from __future__ import annotations

import contextlib
from copy import deepcopy
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from core import file_state

log = logging.getLogger("praxis-core-events")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent.parent)
STATE_DIR = BASE / "memory" / ".state"
JOURNAL = STATE_DIR / "core_events.jsonl"
DELIVERED = STATE_DIR / "core_events_delivered.json"

SCHEMA = "praxis.event.v1"
KEEP = 400                 # компакт журнала: файл >4×KEEP строк → последние KEEP
PAYLOAD_CHARS = 6000       # потолок сериализованного payload НА ЗАПИСИ (как turns._clip)

_LOCK = threading.Lock()   # serializes in-process readers and writers


def enabled() -> bool:
    """Её выключатель источника: PRAXIS_FORGE_EVENTS=0 глушит доставку (журнал живёт).
    Читается живо в точке вызова (образец promises.enabled; не module-level)."""
    value = (os.getenv("PRAXIS_FORGE_EVENTS", "1") or "1").strip().lower()
    return value not in {"0", "off", "false", "no"}


def _clip_payload(payload: dict) -> dict:
    """Потолок на записи: событие — сигнал со ссылками, не контейнер артефактов."""
    try:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return {"unserializable": str(payload)[:200]}
    if len(raw) <= PAYLOAD_CHARS:
        return payload
    clipped = dict(payload)
    # длинные строковые поля режем по очереди, пока не влезет
    for key in sorted(clipped, key=lambda k: -len(str(clipped.get(k) or ""))):
        if isinstance(clipped.get(key), str) and len(clipped[key]) > 200:
            clipped[key] = clipped[key][:200] + "…"
        raw = json.dumps(clipped, ensure_ascii=False, separators=(",", ":"))
        if len(raw) <= PAYLOAD_CHARS:
            return clipped
    return {"clipped": raw[:PAYLOAD_CHARS]}


def emit(kind: str, source: str, payload: dict | None = None,
         dedup_key: str = "", ts: float | None = None) -> dict | None:
    """Записать событие durable (кросс-процессно). -> событие или None. НИКОГДА не бросает.

    ts обязателен в записи (квирк-урок: result.json без finished вечно «свежий»);
    dedup_key — ключ идемпотентной ДОСТАВКИ (дубли строк в журнале допустимы,
    дедуп на потребителе)."""
    try:
        now = float(ts) if ts else time.time()
        event = {
            "schema": SCHEMA,
            "id": f"evt-{int(now * 1000):x}-{uuid.uuid4().hex[:8]}",
            "ts": now,
            "kind": str(kind or "").strip() or "unknown",
            "source": str(source or "").strip() or "unknown",
            "payload": _clip_payload(payload or {}),
            "dedup_key": str(dedup_key or "").strip(),
        }
        line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with _state_locked():
            JOURNAL.parent.mkdir(parents=True, exist_ok=True)
            # Не даём оборванному хвосту склеиться со следующей записью.
            try:
                with JOURNAL.open("rb") as fh:
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) not in (b"\n", b""):
                        # An interrupted write may have ended exactly at '}'.
                        # A separator alone would forge a committed JSONL row.
                        line = b"\x00\n" + line
            except OSError:
                pass  # файла ещё нет / пустой
            fd = os.open(str(JOURNAL), os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
            try:
                written = os.write(fd, line)
                # Короткая запись — не успех. 28.08 на полном диске os.write вернул
                # меньше len(line) в 12 пробах из 124 (все по границе 4096), рвал
                # многобайтовый символ, а emit рапортовал событие записанным. Остаток
                # дописывается; не дописался — честный отказ (None) через общий
                # except, а не тихий обрыв. Оставшийся в журнале огрызок читателя не
                # слепит (_read_journal разбирает по байтам), следующий emit отделит
                # себя превентивным переводом строки.
                while written < len(line):
                    more = os.write(fd, line[written:])
                    if more <= 0:
                        raise OSError(
                            f"короткая запись журнала: {written} из {len(line)} байт")
                    written += more
                os.fsync(fd)
            finally:
                os.close(fd)
            file_state.sync_directory(JOURNAL.parent)
        return event
    except Exception:
        log.warning("core.events.emit не записался (%s/%s)", kind, dedup_key, exc_info=True)
        return None


def _unique_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("ambiguous journal row")
    return value


def _read_journal(*, strict: bool = False, require_file: bool = False, review_key: str = "") -> list[dict]:
    out: list[dict] = []
    try:
        raw = JOURNAL.read_bytes()
    except OSError:
        if strict or require_file:
            raise
        return out
    # Построчно ПО БАЙТАМ, а не текстовым итератором. Рваный многобайтовый символ
    # (короткая запись при полном диске: 28.08 — 12 обрывов из 124 проб, все по
    # границе 4096) ронял UnicodeDecodeError В САМОМ итераторе — мимо построчного
    # except и мимо except OSError. Один битый байт делал журнал нечитаемым НАВСЕГДА,
    # даже когда место освободилось: undelivered падал на каждом вызове, флаг
    # приоритета стоял, все чаты уходили в defer — глухота до рестарта.
    # Байтовый разбор платит за битую строку только ею самой.
    def other_uncommitted_review(data):
        # Only a complete, uniquely attributable JSON object can exclude
        # this key. The missing commit byte never becomes evidence for A.
        if not strict or not review_key:
            return False
        try:
            row = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
            return (isinstance(row, dict) and row.get("ts") and _published_review(row)
                    and row["dedup_key"] != review_key)
        except (ValueError, TypeError, RecursionError):
            return False

    if raw and not raw.endswith(b"\n"):
        start = raw.rfind(b"\n") + 1
        if strict and not other_uncommitted_review(raw[start:]):
            raise ValueError("cannot establish a complete publication history without final LF")
        raw = raw[:start]
    for chunk in raw.split(b"\n"):
        # emit seals a previous unterminated tail with NUL + LF.
        if chunk.endswith(b"\x00") and other_uncommitted_review(chunk[:-1]):
            continue
        if not chunk:
            continue
        try:
            d = json.loads(chunk, object_pairs_hook=_unique_fields) if strict else json.loads(chunk)
            if isinstance(d, dict) and d.get("ts"):
                if strict and d.get("kind") == "forge_review_result" and not _valid_row(d):
                    raise ValueError("damaged review row")
                out.append(d)
            elif strict:
                raise ValueError("invalid journal row")
        except Exception as exc:
            if strict:
                raise ValueError("cannot establish a complete publication history") from exc
            continue  # оборванный хвост/битая строка — не слепим весь журнал
    return out


MAX_DELIVERY_ATTEMPTS = 2   # ядовитое событие (ход падает/крашится) не молотит её вечно


def _load_state() -> dict:
    """{"delivered": {key: ts}, "attempts": {key: n}}; легаси-плоский dict = delivered."""
    try:
        d = json.loads(DELIVERED.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("delivery state is not a JSON object")
        if "delivered" in d or "attempts" in d:
            return {"delivered": dict(d.get("delivered") or {}),
                    "forge_publications": dict(d.get("forge_publications") or {}),
                    "linked_versions": dict(d.get("linked_versions") or {}),
                    "review_versions": list(d.get("review_versions") or []),
                    "attempts": dict(d.get("attempts") or {}),
                    "owner_transport_in_flight": dict(d.get("owner_transport_in_flight") or {}),
                    "owner_transport_retry_at": dict(d.get("owner_transport_retry_at") or {})}
        return {"delivered": d, "attempts": {}, "owner_transport_in_flight": {},
                "owner_transport_retry_at": {}}
    except FileNotFoundError:
        return {"delivered": {}, "attempts": {}, "owner_transport_in_flight": {},
                "owner_transport_retry_at": {}}


def _load_delivered() -> dict:
    return _load_state()["delivered"]


def _save_state(state: dict) -> None:
    file_state.replace_text(DELIVERED, json.dumps(state, ensure_ascii=False, indent=0))


def _key_of(event: dict) -> str:
    return str(event.get("dedup_key") or event.get("id") or "")


def known_keys(*, include_delivered: bool = False) -> set:
    """Все ключи журнала (доставленные и нет) — для реконсайлера («уже есть событие?»)."""
    with _LOCK:
        keys = {_key_of(e) for e in _read_journal() if _valid_row(e) and _key_of(e)}
        if include_delivered:
            keys.update(_load_delivered())
        return keys


_FORGE_KINDS = {"subagent_result", "forge_review_result"}


def _forge_id(e):
    kind, uid = e.get("kind"), e.get("id")
    return uid if isinstance(kind, str) and kind in _FORGE_KINDS and isinstance(uid, str) else ""


def _valid_row(e):
    # Backfill and both consumers need the same definition of a usable row.
    kind, p = e.get("kind"), e.get("payload")
    if not isinstance(kind, str) or not kind or not isinstance(e.get("dedup_key", ""), str):
        return False
    if kind not in _FORGE_KINDS:
        return True
    if (not _forge_id(e) or not isinstance(p, dict)
            or not isinstance(p.get("causality", {}), dict)
            or not isinstance(p.get("reported_inline", False), bool)):
        return False
    if any(not isinstance(p[k], str) for k in ("task_id", "agent_id", "forge_status",
            "role", "status", "review_id", "verdict", "subject_sha256",
            "generation", "result_sha256") if p.get(k) is not None):
        return False
    tests = p.get("tests", {})
    return isinstance(tests, dict) and all(
        type(tests[k]) is int and tests[k] >= 0
        for k in ("passed", "failed", "skipped") if k in tests)


def delivery_key(event):
    """Separate ordinary retry and receipt identity from the logical queue key."""
    version = _published_review(event)
    if version:
        return "forge-review-version:" + version
    key = _key_of(event)
    # Even a damaged review row with this logical name must not consume
    # a later valid repair. Bind such a row only to its own journal id.
    if key.startswith("forge-review:") and _forge_id(event):
        return "forge-review-row:" + event["id"]
    return key


def _bind_legacy_reviews(state, rows):
    # Previous ordinary acknowledgements were keyed by the review name.
    # At most the first visible publication was consumed under that name.
    # Never transfer it to a later correction during migration or compaction.
    for field in ("delivered", "attempts"):
        table = state[field]
        if not any(k.startswith("forge-review:") for k in table):
            continue
        for event in rows:
            key = _key_of(event)
            if key not in table or not key.startswith("forge-review:") or not _valid_row(event):
                continue
            token = delivery_key(event)
            if token != key:
                table.setdefault(token, table.pop(key))


def _ordinary_keys(state, keys):
    """Support legacy consumers that still acknowledge the head by logical key."""
    wanted = {key for key in keys if isinstance(key, str) and key.startswith("forge-review:")}
    if not wanted:
        return keys
    rows = _read_journal(require_file=True)
    mapped = {}
    for key, event in _pending(state, None, set(), rows=rows):
        if key in wanted and key not in mapped:
            mapped[key] = delivery_key(event)
    return [mapped.get(k) if k in wanted else k for k in keys]


def _pending(state, kinds, exclude_keys, *, rows=None):
    exact = state.get("forge_publications", {})
    archived = set(state.get("review_versions", ()))
    if rows is None:
        rows = _read_journal()
    _bind_legacy_reviews(state, rows)
    for e in rows:
        if not _valid_row(e) or (kinds and e["kind"] not in kinds) or _forge_id(e) in exact:
            continue
        key = _key_of(e)
        if (not key or (archived and _published_review(e) in archived)
                or (delivery_key(e) in state["delivered"] and not _exact_link(e))
                or (exclude_keys and (key in exclude_keys or delivery_key(e) in exclude_keys))):
            continue
        yield key, e


def undelivered(kinds: set | None = None, limit: int = 50, *,
                exclude_keys: set[str] | None = None) -> list[dict]:
    """Ordinary consumers still see at most one event per logical key."""
    with _LOCK:
        seen_here, out = set(), []
        for key, e in _pending(_load_state(), kinds, exclude_keys):
            if key not in seen_here:
                seen_here.add(key)
                out.append(e)
        return out[:max(1, int(limit))]


def _review_version(key, payload):
    # Only immutable publication fields count. A matching delivery key alone
    # does not attest the task, subject, roster outcome or verdict.
    fields = ("schema", "task_id", "review_id", "review_task_id", "subject_sha256",
              "outcome_sha256", "verdict", "status")
    if (not isinstance(payload, dict) or not isinstance(key, str)
            or not all(isinstance(payload.get(k), str) and payload[k] for k in fields)
            or payload["schema"] != "praxis.forge-review-result.v1" or payload["status"] != "observed"
            or key != f'forge-review:{payload["task_id"]}:{payload["review_id"]}:{payload["outcome_sha256"]}'):
        return ""
    raw = json.dumps([key, *(payload[k] for k in fields)], separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _published_review(event):
    if (event.get("kind") != "forge_review_result" or event.get("source") != "forge_review"
            or event.get("schema") != SCHEMA or not _valid_row(event)):
        return ""
    return _review_version(event.get("dedup_key"), event.get("payload"))


@contextlib.contextmanager
def review_publication(key, payload):
    """Serialize review publishers through marker commit. Include acknowledged rows."""
    version = _review_version(key, payload)
    if not version or _review_version(key, _clip_payload(payload)) != version:
        raise ValueError("invalid review publication")
    with file_state.locked(DELIVERED.with_suffix(".review.lock")):
        with _state_locked():
            published = version in _load_state().get("review_versions", ())
            if not published:
                try:
                    rows = _read_journal(strict=True, review_key=key)
                except FileNotFoundError:
                    if JOURNAL.is_symlink():
                        raise
                    rows = []
                published = any(_published_review(e) == version for e in rows)
        # emit uses the journal lock itself. Keep only the producer lock here.
        yield published


def forge_publications(exclude_keys):
    """One complete snapshot. Loss and late success can have the same worker key."""
    with _LOCK:
        return [e for _, e in _pending(_load_state(), _FORGE_KINDS, exclude_keys)]


def _exact_link(e):
    data = e.get("payload")
    return (e.get("kind") == "subagent_result" and e.get("source") == "forge"
            and isinstance(data, dict) and data.get("linked_work") is True
            and (bool(data.get("result_sha256")) or data.get("forge_status") == "lost"))


def worker_version(payload):
    """Match the evidence fields used by the linked consumer, not mutable prose."""
    return json.dumps([payload.get(k) for k in (
        "schema", "task_id", "agent_id", "role", "status", "forge_status", "started_at",
        "finished_at", "generation", "result_sha256")]+[bool(payload.get("reported_inline")),
        (payload.get("causality") or {}).get("cancelled_by")], separators=(",", ":"))


def linked_versions():
    """Compacted acknowledgements and still pending publications, by exact bytes."""
    with _LOCK:
        state = _load_state()
        versions = set(state.get("linked_versions", {}).items())
        for _, event in _pending(state, {"subagent_result"}, set()):
            data = event["payload"]
            if event.get("source") == "forge" and data.get("result_sha256"):
                versions.add((_key_of(event), worker_version(data)))
        return versions


def mark_forge_publications(ids, *, validate=None, observed=None):
    """Retire only the exact rows rechecked in the delivery-state transaction."""
    ids = set(ids)
    with _state_locked():
        state = _load_state()
        if observed is not None:
            rows = [e for e in _read_journal(require_file=True) if _forge_id(e) in ids]
            if len(rows) != len(ids) or {e["id"]:e for e in rows} != {i:observed[i] for i in ids}:
                return False
            for event in rows:
                if event.get("kind") == "subagent_result" and event["payload"].get("result_sha256"):
                    state.setdefault("linked_versions", {})[_key_of(event)] = worker_version(event["payload"])
        if validate is not None and not validate():
            return False
        now = time.time()
        state.setdefault("forge_publications", {}).update({uid: now for uid in ids})
        _save_state(state)
        return True


@contextlib.contextmanager
def _state_locked():
    """Serialize append, compaction and delivery-state writes across processes."""
    with _LOCK, file_state.locked(DELIVERED.with_suffix(".lock")):
        yield


def mark_delivered(keys) -> None:
    """Пометить доставленными — ПОСЛЕ реального потребления (модельный ход или
    Telegram send; либо осознанно тихое/ядовитое событие). НЕ до модели/отправки: пометка заранее
    съедала бы завершение навсегда (урок скептиков Этапа 1)."""
    mark_delivered_if(keys, None)


def mark_delivered_if(keys, predicate) -> bool:
    """A new silent disposition needs current authority at the delivery-state write."""
    keys = [str(k) for k in (keys or []) if k]
    if not keys:
        return False
    with _state_locked():
        state = _load_state()
        if predicate is not None and not predicate():
            return False
        keys = [key for key in _ordinary_keys(state, keys) if key]
        if not keys:
            return False
        now = time.time()
        for k in keys:
            state["delivered"][k] = now
            state["attempts"].pop(k, None)
            state["owner_transport_in_flight"].pop(k, None)
            state["owner_transport_retry_at"].pop(k, None)
        _save_state(state)
        return True


def unavailable_owner_transport() -> set[str]:
    with _LOCK:
        state = _load_state()
        now = time.time()
        return set(state["owner_transport_in_flight"]) | {
            key for key, deadline in state["owner_transport_retry_at"].items() if deadline > now}


def owner_transport_delivered(key: str) -> bool:
    with _LOCK:
        return key in _load_delivered()


def reserve_owner_transport(key: str, authority) -> int | None:
    """Reserve the attempt and Bot API custody in one durable state change."""
    with _state_locked():
        state = _load_state()
        held = state["owner_transport_in_flight"]
        retry_at = state["owner_transport_retry_at"]
        now = time.time()
        if (key in held or key in state["delivered"] or retry_at.get(key, 0) > now
                or not authority()):
            return None
        previous = deepcopy(state)
        count = int(state['attempts'].get(key) or 0) + 1
        state['attempts'][key] = count
        retry_at.pop(key, None)
        held[key] = now
        try:
            _save_state(state)
        except OSError:
            # A failed directory sync can follow the rename. The Bot API has
            # received nothing; restore pre-send custody before leaving the lock.
            if _load_state()["owner_transport_in_flight"].get(key) == now:
                _save_state(previous)
            raise
        return count


def release_owner_transport(key: str, *, return_attempt: bool = False,
                            retry_after: int | None = None) -> None:
    """Release custody after affirmative evidence of no transport effect."""
    with _state_locked():
        state = _load_state()
        if state["owner_transport_in_flight"].pop(key, None) is not None:
            if return_attempt:
                count = int(state['attempts'].get(key) or 0) - 1
                if count > 0:
                    state['attempts'][key] = count
                else:
                    state['attempts'].pop(key, None)
            if retry_after is not None:
                state["owner_transport_retry_at"][key] = time.time() + max(1, retry_after)
            _save_state(state)


def bump_attempts(keys) -> dict:
    """Durable-счёт попыток доставки ДО хода/отправки (крашеустойчиво). -> {key: n}.

    Краш посреди хода не теряет событие (оно не delivered) и не молотит её вечно:
    ключ с n > MAX_DELIVERY_ATTEMPTS насос помечает delivered ГРОМКО (лог), не тихо."""
    keys = [str(k) for k in (keys or []) if k]
    if not keys:
        return {}
    with _state_locked():
        state = _load_state()
        out = {}
        for k, token in zip(keys, _ordinary_keys(state, keys)):
            if not token:
                continue
            state["attempts"][token] = int(state["attempts"].get(token) or 0) + 1
            out[k] = state["attempts"][token]
        _save_state(state)
        return out


def next_attempts_if(keys, predicate) -> dict:
    """Read the next attempt number without spending it before a run exists."""
    with _state_locked():
        if not predicate():
            return {}
        state = _load_state()
        keys = list(keys)
        return {key: int(state["attempts"].get(token) or 0) + 1
                for key, token in zip(keys, _ordinary_keys(state, keys))
                if token and token not in state["delivered"]}


def bump_attempts_if(keys, predicate) -> dict:
    """Reserve attempts only if the final authority predicate holds under the state lock."""
    keys = [str(k) for k in (keys or []) if k]
    if not keys:
        return {}
    with _state_locked():
        if not predicate():
            return {}
        state = _load_state()
        out = {}
        for key, token in zip(keys, _ordinary_keys(state, keys)):
            if token:
                state["attempts"][token] = int(state["attempts"].get(token) or 0) + 1
                out[key] = state["attempts"][token]
        _save_state(state)
        return out


def release_attempts(keys, *, expected=None) -> dict:
    """Undo reservations for a proven pre-send hold, without marking delivery."""
    keys = [str(k) for k in (keys or []) if k]
    if not keys:
        return {}
    with _state_locked():
        state = _load_state()
        out = {}
        for logical, key in zip(keys, _ordinary_keys(state, keys)):
            if not key or (expected is not None and state["attempts"].get(key) != expected.get(logical)):
                continue  # Already settled, or a newer reservation owns this counter.
            count = max(0, int(state["attempts"].get(key) or 0) - 1)
            if count:
                state["attempts"][key] = count
            else:
                state["attempts"].pop(key, None)
            out[logical] = count
        if out:
            _save_state(state)
        return out


def compact() -> None:
    """Редкий компакт: журнал → последние KEEP строк; delivered —
    только ключи, чьё событие ещё в журнале (недоставленные НЕ выбрасываются)."""
    with _state_locked():
        try:
            n = 0
            with JOURNAL.open("rb") as fh:
                for n, _ in enumerate(fh, 1):
                    pass
        except OSError:
            return
        if n <= KEEP * 4:
            return
        try:
            rows = _read_journal(strict=True)
        except ValueError:
            # Rewriting just the readable rows would erase evidence of damage.
            return
        state = _load_state()
        _bind_legacy_reviews(state, rows)
        delivered = state["delivered"]
        published = state.get("forge_publications", {})
        prior = set(state.get("review_versions", ()))
        keep: list[dict] = []
        for e in rows[-KEEP:]:
            keep.append(e)
        # недоставленное старше окна не теряем — переносим в хвост
        kept_keys = {_key_of(e) for e in keep}
        kept_ids = {_forge_id(e) for e in keep}
        earlier = []
        for e in rows[:-KEEP]:
            key, uid = _key_of(e), _forge_id(e)
            if not key or _published_review(e) in prior or (delivery_key(e) in delivered and not _exact_link(e)):
                continue
            if uid:
                if uid in published or uid in kept_ids:
                    continue
                kept_ids.add(uid)
            elif key in kept_keys:
                continue
            earlier.append(e)
            kept_keys.add(key)
        # Commit compact evidence before replacing the journal. If either
        # write fails, a restart still has at least one exact publication proof.
        archived = {_published_review(e) for e in rows[:-KEEP]
                    if (_forge_id(e) in published or delivery_key(e) in delivered)}
        archived.discard("")
        if archived - prior:
            state["review_versions"] = sorted(prior | archived)
            _save_state(state)
        keep = earlier + keep
        kept_keys.update(delivery_key(e) for e in keep)
        file_state.replace_text(JOURNAL, "".join(
            json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in keep
        ))
        # A merge or mailbox entry can still be waiting for its producer to
        # clear the outbox marker. Its key outlives the compacted journal row.
        _save_state({"linked_versions": state.get("linked_versions", {}),
                     "review_versions": state.get("review_versions", []),
                     "forge_publications": {k: v for k, v in published.items() if k in kept_ids},
                     "delivered": {k: v for k, v in state["delivered"].items()
                                  if k in kept_keys or k.startswith(
                                      ('deployment:merged:', 'deployment:mailbot_restart:',
                                       'deployment:restart_requested:',
                                       'mail:owner:', 'mail:agent:', 'owner-card:'))},
                     "attempts": {k: v for k, v in state["attempts"].items()
                                  if k in kept_keys or k.startswith('owner-card:')},
                     "owner_transport_in_flight": {k: v for k, v in state["owner_transport_in_flight"].items()
                                                  if k in kept_keys or k.startswith('owner-card:')},
                     "owner_transport_retry_at": {k: v for k, v in state["owner_transport_retry_at"].items()
                                                 if k in kept_keys or k.startswith('owner-card:')}})


def state_line() -> str:
    """Одна строка для наблюдаемости (capabilities): журнал/недоставлено."""
    try:
        with _LOCK:
            rows = _read_journal()
            state = _load_state()
            inflight = state["owner_transport_in_flight"]
            waiting = sum(1 for _ in _pending(state, None, inflight, rows=rows))
        if not rows:
            return ""
        held = len(inflight)
        held_note = f", исход отправки владельцу неизвестен {held}" if held else ""
        return f"события: журнал {len(rows)}, ждут доставки {waiting}{held_note}"
    except Exception:
        return ""
