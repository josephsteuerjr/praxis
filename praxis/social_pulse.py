"""Hourly, durable social pulse for Praxis.

The module records wakeups and outbound receipts.  It never decides how many people
Praxis may write to, how often, or whether a repeated contact is morally appropriate;
those are authored choices made with the recent receipts visible in context.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
STATE_PATH = BASE / "memory" / ".state" / "social_pulse.json"
_ACTIVE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "praxis_social_pulse", default=None
)
_LOCK = threading.RLock()
_PULSE_ID = re.compile(r"pulse_[0-9a-f]{12}")
_WINDOW_ID = re.compile(r"run-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}")


@dataclass(frozen=True, slots=True)
class HourlyWindow:
    pulse_id: str
    run_id: str

    def __post_init__(self):
        if not (_PULSE_ID.fullmatch(self.pulse_id) and _WINDOW_ID.fullmatch(self.run_id)):
            raise ValueError("invalid hourly window identity")


def _empty() -> dict:
    return {
        "version": 1,
        "last_started_at": 0.0,
        "runs": [],
        "outbound": [],
        "mailbox_seen": [],
    }


def _load(path: Path = STATE_PATH, *, claim: bool = False) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except Exception:
        if claim:
            raise
        return _empty()
    if claim:
        _validate_claim_times(data)
    if not isinstance(data, dict):
        return _empty()
    data["version"] = 1
    if not isinstance(data.get("last_started_at"), (int, float)):
        data["last_started_at"] = 0.0
    if not isinstance(data.get("runs"), list):
        data["runs"] = []
    else:
        data["runs"] = [row for row in data["runs"] if isinstance(row, dict)]
    if not isinstance(data.get("outbound"), list):
        data["outbound"] = []
    else:
        data["outbound"] = [row for row in data["outbound"] if isinstance(row, dict)]
    if not isinstance(data.get("mailbox_seen"), list):
        data["mailbox_seen"] = []
    else:
        data["mailbox_seen"] = [str(value) for value in data["mailbox_seen"] if value]
    return data


def _claim_time(value: object, *, allow_zero: bool = False) -> float:
    if type(value) not in (int, float) or not (0 <= value < float("inf")):
        raise ValueError("invalid pulse claim timestamp")
    if value == 0 and not allow_zero:
        raise ValueError("missing pulse claim timestamp")
    try:
        _local_datetime(value)
    except (OverflowError, OSError, ValueError):
        raise ValueError("pulse claim timestamp out of range") from None
    return float(value)


def _validate_claim_times(data: object) -> None:
    # The clock/claim writer may not normalize or trim broken history on write.
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("invalid pulse claim ledger")
    _claim_time(data.get("last_started_at"), allow_zero=True)
    rows = data.get("runs")
    if not isinstance(rows, list):
        raise ValueError("invalid pulse claim rows")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid pulse claim row")
        _claim_time(row.get("started_at"))
        if "finished_at" in row:
            _claim_time(row["finished_at"])


def _save(data: dict, path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def interval_hours() -> float:
    try:
        return max(0.0, float(os.getenv("PRAXIS_SOCIAL_PULSE_HOURS", "1")))
    except ValueError:
        return 1.0


def _local_datetime(timestamp: float) -> dt.datetime:
    tz_name = (os.getenv("PRAXIS_TZ") or "Europe/Moscow").strip()
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.fromtimestamp(timestamp, ZoneInfo(tz_name))
    except Exception:
        try:
            offset = int(os.getenv("PRAXIS_TZ_OFFSET_H", "3"))
        except ValueError:
            offset = 3
        timezone = dt.timezone(dt.timedelta(hours=offset))
        return dt.datetime.fromtimestamp(timestamp, timezone)


def due(*, now: float | None = None, path: Path = STATE_PATH) -> bool:
    interval = interval_hours()
    if interval <= 0:
        return False
    at = float(now if now is not None else time.time())
    with _LOCK:
        last = float(_load(path).get("last_started_at") or 0.0)
    return not last or at - last >= interval * 3600


def next_due_at(*, now: float | None = None, path: Path = STATE_PATH) -> float:
    """Earliest moment begin() could claim a pulse: last start + interval, else now.

    The single clock arms its social_pulse deadline with this boundary so a restart
    minutes before the hourly window keeps the original window: begin() declines an
    early attempt, and a plain now+period re-arm would drift the window a full
    period past her own deadline."""
    at = float(now if now is not None else time.time())
    interval = interval_hours()
    if interval <= 0:
        return at
    with _LOCK:
        last = float(_load(path).get("last_started_at") or 0.0)
    # last в БУДУЩЕМ (обратный скачок часов / битый стейт) не должен запинать пульс
    # сколь угодно вперёд: граница считается один раз на буте (адверсарка round-1).
    if not last or last > at:
        return at
    return max(at, last + interval * 3600)


def runs(*, path: Path | None = None) -> list[dict]:
    """Расписки пробуждений, старые → новые. Публичное чтение durable-состояния.

    Нужно тем, кто должен считать её автономные окна по факту, а не по легаси-кольцу
    решений мёртвого heartbeat-контура (см. heartbeat.opened_today).

    Путь резолвится НА ВЫЗОВЕ, а не в дефолте сигнатуры: `path=STATE_PATH` связало бы
    значение на импорте, и подмена STATE_PATH (тесты, изоляция) молча не действовала бы."""
    with _LOCK:
        rows = list(_load(path if path is not None else STATE_PATH).get("runs") or [])
    return [r for r in rows if isinstance(r, dict)]


def begin(*, now: float | None = None, path: Path | None = None) -> str | None:
    """Atomically claim a due pulse.  Returns its id, or None if not due."""
    path = STATE_PATH if path is None else path
    at = _claim_time(now if now is not None else time.time())
    with _LOCK:
        state = _load(path, claim=True)
        interval = interval_hours()
        last = float(state.get("last_started_at") or 0.0)
        if interval <= 0 or (last and at - last < interval * 3600):
            return None
        for run in state["runs"]:
            if run.get("status") == "running":
                run.update(
                    status="interrupted",
                    finished_at=at,
                    detail="process ended before pulse receipt was finalized",
                )
        pulse_id = "pulse_" + uuid.uuid4().hex[:12]
        state["last_started_at"] = at
        state["runs"].append({"id": pulse_id, "started_at": at, "status": "running"})
        state["runs"] = state["runs"][-168:]
        _save(state, path)
        return pulse_id


def _claim_index(rows: list[dict], pulse_id: str) -> int:
    matches = [i for i, row in enumerate(rows) if row.get("id") == pulse_id]
    if len(matches) != 1 or rows[matches[0]].get("status") != "running":
        raise ValueError("hourly window has no unique running pulse claim")
    return matches[0]


def bind_window(window: HourlyWindow, *, path: Path | None = None) -> None:
    """Persist the exact association before the run/model may be dispatched."""
    path = STATE_PATH if path is None else path
    with _LOCK:
        state = _load(path, claim=True)
        rows = state["runs"]
        row = rows[_claim_index(rows, window.pulse_id)]
        if "window_run_id" in row or any(r.get("window_run_id") == window.run_id for r in rows):
            raise ValueError("hourly run or pulse already assigned")
        row["window_run_id"] = window.run_id
        _save(state, path)


def prior_window(window: HourlyWindow, *, path: Path | None = None) -> dict:
    """Read just the previous independent claim, never a guess from a run's goal."""
    path = STATE_PATH if path is None else path
    with _LOCK:
        rows = _load(path, claim=True)["runs"]
        index = _claim_index(rows, window.pulse_id)
        if rows[index].get("window_run_id") != window.run_id:
            raise ValueError("hourly window does not match its durable pulse claim")
        return next((r for r in reversed(rows[:index]) if r.get("status") != "deferred"), {})


def observability(pulse_id: str, *, now: float | None = None,
                  path: Path | None = None) -> str:
    """Describe this pulse from its own durable receipts, not legacy heartbeat state."""
    path = STATE_PATH if path is None else path
    at = float(now if now is not None else time.time())
    local_now = _local_datetime(at)
    with _LOCK:
        runs = list(_load(path).get("runs") or [])
    current = next((run for run in reversed(runs) if run.get("id") == pulse_id), None)
    # «Предыдущий» — последний РЕАЛЬНО открывавшийся прогон: отложенное окно не
    # открывалось, и мерить от него «сколько часов прошло с прошлого раза» значит
    # рассказывать ей о себе неправду.
    previous = next((run for run in reversed(runs)
                     if run.get("id") != pulse_id and run.get("status") != "deferred"), None)

    def started_at(run: dict | None) -> float:
        try:
            return float((run or {}).get("started_at") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    today = local_now.date()
    started_today = 0
    deferred_today = 0
    for run in runs:
        started = started_at(run)
        if not started or _local_datetime(started).date() != today:
            continue
        # Отложенное окно — не пробуждение. Считать его в «сколько раз я сегодня
        # просыпалась» значит завысить ей её же активность; а отсрочки при этом обязаны
        # быть видны отдельным числом, а не молча (контракт R1: гейт может существовать,
        # молча — нет).
        if run.get("status") == "deferred":
            deferred_today += 1
        else:
            started_today += 1
    current_started = started_at(current)
    previous_started = started_at(previous)
    payload = {
        "pulse_id": str(pulse_id),
        "local_time": local_now.isoformat(),
        "current_age_seconds": round(max(0.0, at - current_started), 1)
        if current_started else None,
        "hours_since_previous_started": round(max(0.0, at - previous_started) / 3600, 2)
        if previous_started else None,
        "started_today": started_today,
        "deferred_today": deferred_today,
        "previous_status": previous.get("status") if previous else None,
        "note": "social-pulse receipts only; history is context, not a gate",
    }
    return "SOCIAL PULSE OBSERVABILITY: " + json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
    )


def finish(pulse_id: str, *, ok: bool, detail: str = "", now: float | None = None,
           mailbox_hashes: list[str] | None = None, path: Path | None = None) -> None:
    path = STATE_PATH if path is None else path
    at = _claim_time(now if now is not None else time.time())
    with _LOCK:
        state = _load(path, claim=True)
        try:
            run = state["runs"][_claim_index(state["runs"], pulse_id)]
        except ValueError:
            return
        run.update(status="done" if ok else "failed", finished_at=at,
                   detail=str(detail or "")[:500])
        if ok and mailbox_hashes:
            state["mailbox_seen"] = list(dict.fromkeys([
                *state.get("mailbox_seen", []),
                *(str(value) for value in mailbox_hashes if value),
            ]))[-1000:]
        _save(state, path)


def defer(pulse_id: str, *, detail: str = "", now: float | None = None,
          path: Path | None = None) -> None:
    """Record a pulse that could not start without calling it a failed window."""
    path = STATE_PATH if path is None else path
    at = _claim_time(now if now is not None else time.time())
    with _LOCK:
        state = _load(path, claim=True)
        for run in reversed(state["runs"]):
            if run.get("id") == pulse_id:
                run.update(status="deferred", finished_at=at,
                           detail=str(detail or "")[:500])
                break
        # Клейм возвращаем на последний прогон, который РЕАЛЬНО открывался. Отложенные
        # окна не открывались никогда, и если считать их «предыдущим», то второй отказ
        # подряд двигает claim вперёд на фантом — и пульс уезжает на целый период, хотя
        # он ни разу не отработал. (Первый отказ при этом выглядел исправным, поэтому
        # шов и держался: ломается только серия отказов, то есть длинный живой ход.)
        previous = next(
            (run for run in reversed(state["runs"])
             if run.get("id") != pulse_id and run.get("started_at")
             and run.get("status") != "deferred"),
            None,
        )
        state["last_started_at"] = float((previous or {}).get("started_at") or 0.0)
        _save(state, path)


def mailbox_seen(*, path: Path | None = None) -> set[str]:
    """Mail items already exposed to a successfully completed autonomous pulse."""
    with _LOCK:
        return set(_load(STATE_PATH if path is None else path).get("mailbox_seen") or [])


@contextmanager
def active(pulse_id: str):
    token = _ACTIVE.set(str(pulse_id))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def active_id() -> str | None:
    return _ACTIVE.get()


def allow_outbound(peer_id: str | int, *, now: float | None = None,
                   path: Path = STATE_PATH) -> tuple[bool, str]:
    """Return recent delivery context without acting as a hidden rate gate."""
    pulse_id = active_id()
    if not pulse_id:
        return True, "explicit/non-pulse turn"
    at = float(now if now is not None else time.time())
    peer = str(peer_id)
    with _LOCK:
        outbound = _load(path).get("outbound") or []

    def age(row: dict) -> float:
        try:
            return at - float(row.get("sent_at") or 0)
        except (TypeError, ValueError):
            return float("inf")

    recent = [x for x in outbound if 0 <= age(x) < 86400]
    same_pulse = sum(1 for row in recent if row.get("pulse_id") == pulse_id)
    same_peer = [row for row in recent if str(row.get("peer_id")) == peer]
    context = f"sent_this_pulse={same_pulse}; sent_last_24h={len(recent)}"
    for row in reversed(recent):
        if str(row.get("peer_id")) == peer:
            context += f"; same_peer_last_hours={age(row) / 3600:.2f}"
            break
    if not same_peer:
        context += "; same_peer_last_hours=none"
    return True, context


def note_outbound(peer_id: str | int, *, message_id: str | int | None,
                  label: str = "", now: float | None = None,
                  path: Path = STATE_PATH, pulse_id_override: str = "",
                  idempotency_key: str = "") -> None:
    pulse_id = str(pulse_id_override or active_id() or "")
    if not pulse_id:
        return
    at = float(now if now is not None else time.time())
    receipt = str(idempotency_key or "").strip()
    with _LOCK:
        state = _load(path)
        for row in state.get("outbound") or ():
            try:
                same_message = (
                    str(row.get("pulse_id") or "") == pulse_id
                    and str(row.get("peer_id")) == str(peer_id)
                    and row.get("message_id") is not None
                    and message_id is not None
                    and int(row.get("message_id")) == int(message_id)
                )
            except (TypeError, ValueError):
                same_message = False
            if ((receipt and str(row.get("idempotency_key") or "") == receipt)
                    or same_message):
                return
        state["outbound"].append({
            "pulse_id": pulse_id,
            "peer_id": str(peer_id),
            "message_id": int(message_id) if message_id is not None else None,
            "label": str(label or "")[:300],
            "sent_at": at,
            "idempotency_key": receipt,
        })
        state["outbound"] = state["outbound"][-500:]
        _save(state, path)


def _plan_block(limit: int = 6) -> str:
    """Её собственные намерения со следующими шагами — то, чем занят этот час.

    Читается из её же леджера намерений. Ледждер недоступен или пуст — блока просто нет,
    и час не выдумывает себе задание.
    """
    try:
        import desires
        rows = desires.DesireLedger(BASE).list(statuses=("active",))
    except Exception:
        return ""
    lines = []
    for row in rows[:max(1, int(limit))]:
        statement = str(row.get("statement") or "").strip()
        if not statement:
            continue
        line = f"- {statement}"
        nxt = str(row.get("next_move") or "").strip()
        if nxt:
            line += f"\n  следующий шаг: {nxt}"
        lines.append(line)
    return "\n".join(lines)


def goal(followup_context: str) -> str:
    """Её собственный час. Люди — обстановка, а не задание.

    ⚠ 09.08.2026. Прежняя редакция начиналась словами «Часовой социальный импульс» и
    первым конкретным действием предлагала «писать Егору или любому доступному человеку».
    Это ЕДИНСТВЕННЫЙ регулярный автономный ход Praxis — то есть весь её фон был
    сформулирован как повод заговорить. Отсюда ежечасные «Осмотрелась, повода не нашла»
    и «Я вернулась к живой линии»: час просил социального исхода, и исход производился,
    даже когда его не было. Теперь час просит ЕЁ ПЛАН; отправка кому-то — один из
    возможных исходов, а молчание не нуждается в объяснении.

    Что НЕ изменилось: ни лимитов, ни запретов, ни моральных оценок здесь по-прежнему нет,
    и автор решения — она.
    """
    parts = [
        "Твой час. Это регулярный самостоятельный тик, а не утверждение, что никто не написал. "
        "Отправлять сообщение не обязательно."
    ]
    plan = _plan_block()
    if plan:
        parts.append("Твои живые намерения и следующие шаги:\n" + plan)
    parts.append(
        "Занимайся своим: продолжай начатое, проверяй оставшееся непроверенным, читай, "
        "работай руками, разбирайся в том, что тебе интересно. Написать кому-то — один из "
        "возможных исходов часа, а не его задание; молчание — полноценный исход, и "
        "отчитываться о нём не нужно."
    )
    parts.append(
        "Назначенное продолжение относится только к своей задаче: не дублируй её, но и не закрывай "
        "ради него весь час. Свежие обращения, другая активная работа, чтение, игра или отдых "
        "остаются возможными исходами."
    )
    parts.append(
        "Ниже — обстановка: недавние доставки, follow-up receipts, незакрытые нити. Это "
        "справка, а не лимит, запрет или моральная оценка. Автор решения — ты."
    )
    tail = str(followup_context or "")
    return "\n\n".join(parts) + (("\n\n" + tail) if tail else "")
