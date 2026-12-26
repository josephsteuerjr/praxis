"""
Praxis — восприятие как её орган (PASS 21): рычаги вместо хардкода, причины пропуска видимы.

Хартия §6: ничто не держит меня насильно; дебаунс, кулдауны и opt-in порог ACK-шума —
видимые настраиваемые механические рычаги (manage_perception), а не моральные фильтры.
Env остаётся дефолтом (слово владельца при старте), мой персист лежит поверх и читается ЖИВО в
точке решения — смена темпа не требует рестарта. У каждого рычага — широкие физические
границы (⚙ защита от крэша, не поведение) и честный источник значения: default | env |
praxis | the owner.

Каждый пропуск до голоса получает причину — это разные состояния, не одно молчание:
  * не_увидела      — сообщение не дошло до меня физически (сюда же сломанный сенсор);
  * не_сочла_важным — увидела и решила не просыпаться (reflex-шум, ответ на границу);
  * отложила        — кулдаун/занятость: вернусь (defer, коллизия хода, устаревший wake);
  * запретил_егор   — его рычаг: freeze, allowlist, режим комнаты, panic.
Фоновый групповой поток (не адресовано мне) — не пропуск, а среда: он копится в буфере как
контекст; здесь только агрегированный счётчик, не по-событийная запись. Удержания ПОСЛЕ
голоса уже видимы в turns.jsonl (held+why) — этот журнал закрывает дыру ДО голоса.

Журнал пропусков — кольцевой jsonl (образец rails.denials): дешёвый append, никогда не
роняет вызвавшего; частые одинаковые пропуски (spам в не-allowlisted группе) схлопываются
в одну запись с счётчиком за окно.
"""

from __future__ import annotations
import frame_language
import interface_language

import datetime as _dt
import praxis_time
import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("praxis-perception")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
STATE_PATH = BASE / "memory" / ".state" / "perception.json"
SKIPS_PATH = BASE / "memory" / ".state" / "perception_skips.jsonl"
JOURNAL_DIR = BASE / "memory" / "journal"

SKIPS_KEEP = 300
_DETAIL_MAX = 160
_COALESCE_SEC = 600.0      # одинаковые (stage, chat) в окне схлопываются в одну запись
_AMBIENT_FLUSH_SEC = 60.0  # фоновый счётчик персистится не чаще раза в минуту

# «мой_ритм» — пропуск по МОЕЙ собственной границе (окно сна, режим комнаты, который
# поставила я). До этого такие случаи классифицировались как «запретил_егор», и я
# читала собственное решение как чужой запрет — ровно та подмена авторства, ради
# которой этот словарь и заводился.
CLASSES = ("не_увидела", "не_сочла_важным", "отложила", "запретил_егор", "мой_ритм")

# Рычаги: env — дефолт владельца, мой персист поверх; границы — физика (широкие), не поведение.
KNOBS: dict[str, dict] = {
    "debounce_sec": dict(env="PRAXIS_DEBOUNCE_SEC", default=4.0, lo=0.0, hi=120.0, kind="float",
                         desc="склейка всплеска сообщений перед ходом, сек"),
    "cooldown_dm": dict(env="PRAXIS_COOLDOWN_DM", default=8.0, lo=0.0, hi=3600.0, kind="float",
                        desc="мой темп в личках, сек между ходами"),
    "cooldown_group": dict(env="PRAXIS_COOLDOWN_GROUP", default=300.0, lo=0.0, hi=7200.0,
                           kind="float", desc="мой темп фоновых групповых ходов, сек (quiet ×2)"),
    "cooldown_addressed": dict(env="PRAXIS_COOLDOWN_ADDRESSED", default=180.0, lo=0.0, hi=7200.0,
                               kind="float", desc="мой темп после @mention/reply в группе, сек"),
    "group_ack_max_len": dict(env="PRAXIS_GROUP_ACK_MAX_LEN", default=0, lo=0, hi=200,
                              kind="int", desc="порог «шума» в группе: короче — reflex не будит "
                              "(0 = по длине не резать)"),
    "missed_dm_hours": dict(env="PRAXIS_MISSED_DM_HOURS", default=48.0, lo=1.0, hi=720.0,
                            kind="float", desc="как далеко смотрю пропущенные ЛС после рестарта, ч"),
    "forge_event_gap_sec": dict(env="PRAXIS_FORGE_EVENT_GAP", default=15.0, lo=0.0, hi=3600.0,
                                kind="float", desc="зазор между forge-event ходами, сек "
                                "(события коалесцируются, не теряются)"),
    "narration_gap_sec": dict(env="PRAXIS_NARRATION_GAP", default=20.0, lo=0.0, hi=3600.0,
                              kind="float", desc="зазор между наррациями в один тред, сек "
                              "(мой темп рассказа по ходу работы)"),
}

KNOB_DESCRIPTION_KEYS = {'debounce_sec': 'helper.perception.module.56', 'cooldown_dm': 'helper.perception.module.58', 'cooldown_group': 'helper.perception.module.60', 'cooldown_addressed': 'helper.perception.module.62', 'group_ack_max_len': 'helper.perception.module.64', 'missed_dm_hours': 'helper.perception.module.67', 'forge_event_gap_sec': 'helper.perception.module.69', 'narration_gap_sec': 'helper.perception.module.72'}

_CACHE = {"mtime": None, "data": {}}
_LAST_SKIP: dict[tuple, dict] = {}     # (stage, chat) -> {ts, n} — схлопывание повторов
_AMBIENT: dict[str, dict] = {}         # date -> {chat: n} — фоновый групповой поток (RAM)
_AMBIENT_FLUSHED = {"ts": 0.0}


_HEALTH_LOCK = threading.RLock()
_HEALTH_PENDING = {}
_HEALTH_FLUSHED = {}
_HEALTH_KINDS = {"room", "dm", "owner_dm", "broadcast", "unknown"}
_HEALTH_TIMES = {"observed_since", "acknowledged_at"} | {
    f"last_{kind}_{stage}" for kind in _HEALTH_KINDS
    for stage in ("raw", "saved", "signal")}


def _health_path():
    return BASE / "memory" / ".state" / "chat_availability.json"


def _health_time(value):
    # Bounded finite Unix seconds (through year 9999); excludes NaN/Inf.
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= 253402300799):
        raise ValueError("invalid health timestamp")
    return float(value)


def _health_load():
    try:
        data = json.loads(_health_path().read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != 2:
            raise ValueError("invalid or legacy health schema")
        if data.keys() - (_HEALTH_TIMES | {"version", "acknowledged", "recovery"}):
            raise ValueError("unknown health field")
        for key in data.keys() & _HEALTH_TIMES:
            _health_time(data[key])
        for key in ("acknowledged", "recovery"):
            if key in data and not isinstance(data[key], str):
                raise ValueError("invalid health marker")
        return data
    except FileNotFoundError:
        return {"version": 2}
    except (ValueError, TypeError, UnicodeError) as exc:
        log.warning("chat availability state recovered: %s", type(exc).__name__)
        return {"version": 2, "recovery": type(exc).__name__}


def _health_save(data):
    import tempfile
    path = _health_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".chat-health-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _health_flush(now, *, acknowledge=None):
    from self_model import FileLock
    path = _health_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize the entire read/merge/replace transaction across processes.
    with FileLock(path.with_suffix(".lock"), timeout=2.0,
                  stale_after=300.0, heartbeat=5.0):
        data = _health_load()
        for key, value in _HEALTH_PENDING.get(str(path), {}).items():
            if key == "observed_since":
                data[key] = min(data.get(key, value), value)
            else:
                data[key] = max(data.get(key, 0), value)
        data.setdefault("observed_since", now)
        if acknowledge is not None:
            data.update(acknowledged=acknowledge, acknowledged_at=now)
        _health_save(data)
        _HEALTH_PENDING.pop(str(path), None)  # failed writes retain retry data
        _HEALTH_FLUSHED[str(path)] = time.monotonic()
        return data


def note_chat_activity(stage: str, *, kind: str, now=None):
    """Receive metadata; event-driven flush at most once/60s/process, no timer.

    Crash loses unflushed tail since last flush, potentially arbitrarily old if
    no further event/pulse occurred. Pulse flushes before using observations.
    """
    if stage not in {"raw", "saved", "signal"} or kind not in _HEALTH_KINDS:
        raise ValueError((stage, kind))
    now = _health_time(time.time() if now is None else now)
    with _HEALTH_LOCK:
        path = str(_health_path())
        pending = _HEALTH_PENDING.setdefault(path, {})
        pending.setdefault("observed_since", now)
        key = f"last_{kind}_{stage}"
        pending[key] = max(pending.get(key, 0), now)
        if time.monotonic() - _HEALTH_FLUSHED.get(path, float("-inf")) >= 60:
            # Bound failed attempts too; pulse can always retry immediately.
            _HEALTH_FLUSHED[path] = time.monotonic()
            _health_flush(now)


def chat_availability(*, connected: bool, expected_disconnect: bool,
                      epoch_status: dict, now=None):
    """Prepare a cue on the existing hourly wake; no RPC, messages or room changes.

    Completion markers survive restart. Only a new admitted room signal rearms the cue;
    raw/filtered traffic alone does not cause hourly repeats. Missing history starts
    an observation window, not an invented three-hour outage.
    """
    now = time.time() if now is None else float(now)
    with _HEALTH_LOCK:
        data = _health_flush(_health_time(now))
        anchor = data.get("last_room_signal", data["observed_since"])
        if now - anchor < 3 * 3600:
            return None
        if epoch_status.get("error"):
            reason = "context_status_unknown"
        elif epoch_status.get("pending"):
            reason = "saved_incoming_context_blocked"
        elif expected_disconnect:
            reason = "transport_intentionally_off"
        elif not connected:
            reason = "transport_disconnected"
        elif data.get("last_room_raw", 0) > anchor:
            reason = "room_received_without_room_signal"
        else:
            reason = "transport_quiet_not_proof_of_empty_chats"
        key = f"{anchor}:{reason}"
        if data.get("acknowledged") == key:
            return None
        receipt = dict(source="perception.chat_availability", checked_at=now,
                       silence_since=anchor, threshold_sec=10800, reason=reason,
                       connected=connected, expected_disconnect=expected_disconnect,
                       epoch=epoch_status, observations=data,
                       acknowledgment_contract="normal_window_completion_not_exposure",
                       persistence="coalesced_60s_unflushed_tail_lost_on_crash")
        return key, (
            "Проверка доступности чатов: " + json.dumps(receipt, ensure_ascii=False)
            + "\nЭто повод проверить собственный runtime и сохранённые обращения, не доказательство "
              "пустых чатов. Только room signal сбрасывает 3ч, DM/owner/broadcast отдельно; "
              "saved — intake, не доставка контекста; normal window не exposure. Не требуется писать людям, "
              "менять границы комнат или автоматически читать все лички."
        )


def acknowledge_chat_availability(key: str, *, now=None):
    """Normal task-window completion, NOT exposure of this cue to the model."""
    if not isinstance(key, str):
        raise ValueError("invalid completion key")
    with _HEALTH_LOCK:
        _health_flush(_health_time(time.time() if now is None else now), acknowledge=key)


# --------------------------------------------------------------------------- #
#  персист и значения
# --------------------------------------------------------------------------- #
def _state() -> dict:
    """Живое чтение персиста с кэшем по mtime — дёшево на каждое сообщение."""
    try:
        m = STATE_PATH.stat().st_mtime_ns
    except OSError:
        _CACHE.update(mtime=None, data={})
        return {}
    if _CACHE["mtime"] != m:
        try:
            d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            _CACHE.update(mtime=m, data=d if isinstance(d, dict) else {})
        except Exception:
            _CACHE.update(mtime=m, data={})
    return _CACHE["data"]


def _save_state(d: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)
    _CACHE.update(mtime=None)  # перечитать при следующем value()


def _parse(knob: str, raw) -> object | None:
    meta = KNOBS[knob]
    try:
        if meta["kind"] == "float":
            return float(raw)
        if meta["kind"] == "int":
            return int(float(raw))
        if meta["kind"] == "hours":
            s = str(raw).strip()
            import heartbeat
            heartbeat.parse_hours(s)  # валидация формата «1-8» / «22-6» / «»
            return s
    except Exception:
        return None
    return None


def _in_bounds(knob: str, val) -> bool:
    meta = KNOBS[knob]
    if meta["kind"] == "hours":
        return True
    return meta["lo"] <= val <= meta["hi"]


def value(knob: str):
    """Эффективное значение рычага: персист (praxis/the owner) → env → default. Живо."""
    meta = KNOBS.get(knob)
    if meta is None:
        raise KeyError(knob)
    ov = (_state().get("overrides") or {}).get(knob)
    if isinstance(ov, dict) and "value" in ov:
        parsed = _parse(knob, ov["value"])
        if parsed is not None and _in_bounds(knob, parsed):
            return parsed
    raw = os.getenv(meta["env"])
    if raw not in (None, ""):
        parsed = _parse(knob, raw)
        if parsed is not None:
            return parsed
    return meta["default"]


def source_of(knob: str) -> str:
    ov = (_state().get("overrides") or {}).get(knob)
    if isinstance(ov, dict) and "value" in ov:
        return str(ov.get("by") or "praxis")
    if os.getenv(KNOBS[knob]["env"]) not in (None, ""):
        return "env"
    return "default"


@frame_language.pinned
def effective() -> list[dict]:
    """Полная таблица рычагов для тула/пульта/rails: значение, источник, границы, описание."""
    out = []
    for knob, meta in KNOBS.items():
        row = {"knob": knob, "value": value(knob), "source": source_of(knob),
               "env": meta["env"], "default": meta["default"], "desc": frame_language.text(KNOB_DESCRIPTION_KEYS[knob]) if knob in KNOB_DESCRIPTION_KEYS else meta["desc"], "desc_key": KNOB_DESCRIPTION_KEYS.get(knob, "")}
        if meta["kind"] != "hours":
            row["bounds"] = [meta["lo"], meta["hi"]]
        ov = (_state().get("overrides") or {}).get(knob) or {}
        if ov.get("reason"):
            row["reason"] = str(ov["reason"])[:200]
        if ov.get("ts"):
            row["since"] = ov["ts"]
        out.append(row)
    return out


@frame_language.pinned
def set_knob(knob: str, raw_value, *, by: str = "praxis", reason: str = "") -> dict:
    """Поставить рычаг (живо, без рестарта). by: praxis | the owner — источник честно виден."""
    if knob not in KNOBS:
        return {"ok": False, "error": frame_language.text('helper.perception.set_knob.180', p0=f'{knob}', p1=f"{', '.join(KNOBS)}")}
    parsed = _parse(knob, raw_value)
    if parsed is None:
        return {"ok": False, "error": frame_language.text('helper.perception.set_knob.183', p0=f'{raw_value}', p1=f'{knob}', p2=f"{KNOBS[knob]['kind']}")}
    if not _in_bounds(knob, parsed):
        meta = KNOBS[knob]
        return {"ok": False, "error": frame_language.text('helper.perception.set_knob.187', p0=f'{parsed}', p1=f"{meta['lo']}", p2=f"{meta['hi']}")}
    st = dict(_state())
    ov = dict(st.get("overrides") or {})
    old = value(knob)
    ov[knob] = {"value": parsed, "by": by, "reason": (reason or "")[:200],
                "ts": _dt.datetime.now().isoformat(timespec="minutes")}
    st["overrides"] = ov
    try:
        _save_state(st)
    except Exception as e:
        log.warning("perception.set_knob: персист не удался", exc_info=True)
        return {"ok": False, "error": frame_language.text('helper.perception.set_knob.199', p0=f'{type(e).__name__}')}
    _journal(frame_language.text('helper.perception.set_knob.200', p0=f'{knob}', p1=f'{old}', p2=f'{parsed}', p3=f'{by}')
             + (f", {reason[:120]}" if reason else "") + ")")
    _spine(f"{knob}: {old} → {parsed}", {"knob": knob, "old": old, "new": parsed,
                                         "by": by, "reason": (reason or "")[:200]})
    return {"ok": True, "old": old, "new": parsed}


@frame_language.pinned
def reset_knob(knob: str, *, by: str = "praxis") -> dict:
    if knob not in KNOBS:
        return {"ok": False, "error": frame_language.text('helper.perception.reset_knob.209', p0=f'{knob}')}
    st = dict(_state())
    ov = dict(st.get("overrides") or {})
    if knob not in ov:
        return {"ok": False, "error": frame_language.text('helper.perception.reset_knob.213', p0=f'{knob}')}
    old = value(knob)
    ov.pop(knob, None)
    st["overrides"] = ov
    _save_state(st)
    _journal(frame_language.text('helper.perception.reset_knob.218', p0=f'{knob}', p1=f'{old}', p2=f'{by}'))
    _spine(frame_language.text('helper.perception.reset_knob.219', p0=f'{knob}'), {"knob": knob, "old": old, "by": by})
    return {"ok": True, "old": old, "new": value(knob)}


def _journal(msg: str) -> None:
    try:
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
        # ⚠ ДЕНЬ И ЧАС — ЕЁ, а не контейнера. `date.today()` и `datetime.now()` читают
        # СИСТЕМНЫЙ пояс, а в контейнере задан только PRAXIS_TZ: с 00:00 до 04:00 по
        # Самаре запись уходила во ВЧЕРАШНИЙ файл, а час внутри строки был UTC.
        # Имя файла и штамп строки берутся из ОДНОГО источника: иначе расхождение
        # переезжает внутрь файла, где его труднее заметить.
        p = JOURNAL_DIR / f"{praxis_time.day_key()}.md"
        if not p.exists():
            p.write_text(f"# {praxis_time.day_key()}\n\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            fh.write(frame_language.text('helper.perception._journal.235', p0=f'{praxis_time.now():%H:%M}', p1=f'{msg}'))
    except Exception:
        log.debug("journal perception не удался", exc_info=True)


def _spine(text: str, meta: dict) -> None:
    try:
        import memory_life as life
        life.append_event(kind="perception_change", chat_id=None, actor="Praxis",
                          direction="internal", text=text[:300], source="perception",
                          salience=1, meta=meta)
    except Exception:
        log.debug("perception: событие в spine не записалось", exc_info=True)


# --------------------------------------------------------------------------- #
#  журнал пропусков
# --------------------------------------------------------------------------- #
def _skip_meta(meta: dict | None) -> dict:
    """Small allowlisted provenance payload for pre-voice decisions.

    Список белый ради размера записи, а не ради запрета: журнал — кольцо, и произвольный
    payload вытеснил бы из него причины пропусков. Новую провенанс-строку сюда добавляют
    вместе с её потребителем (`dropped`/`owner_lost` читает canary.dropped_addresses,
    `carried`/`waiting` — canary.coalesced_addresses).
    """
    if not isinstance(meta, dict):
        return {}
    clipped = {}
    limits = {"mode": 20, "mode_set_by": 40, "mode_reason": 200, "mode_until": 40,
              "dropped": 24, "owner_lost": 8, "carried": 24, "waiting": 24}
    for key, limit in limits.items():
        value = meta.get(key)
        if value not in (None, ""):
            clipped[key] = str(value)[:limit]
    return clipped


def note_skip(stage: str, klass: str, *, chat_id=None, detail: str = "",
              meta: dict | None = None, count_repeats: bool = True) -> None:
    """Причина пропуска — дешёвая строка в кольцо.

    Обычные повторы считаются событиями и периодически сбрасывают число повторов в новую
    строку. Механический retry одного непрерывного условия может передать
    ``count_repeats=False``: тогда журнал показывает эпизод, а не частоту scheduler tick.
    """
    try:
        if klass not in CLASSES:
            klass = "не_увидела"
        skip_meta = _skip_meta(meta)
        signature_detail = "" if not count_repeats else str(detail or "")[:_DETAIL_MAX]
        signature = (
            stage,
            str(chat_id) if chat_id is not None else "",
            klass,
            signature_detail,
            json.dumps(skip_meta, ensure_ascii=False, sort_keys=True),
            bool(count_repeats),
        )
        now = time.time()
        prev = _LAST_SKIP.get(signature)
        if prev and now - prev["ts"] < _COALESCE_SEC:
            if count_repeats:
                prev["n"] += 1  # только действительно отдельные причины считаются
            else:
                # Скользящее окно: пока механический retry не замолкал на десять минут,
                # это один и тот же эпизод, а не новая тысяча решений Praxis.
                prev["ts"] = now
            return
        n_prev = (prev or {}).get("n", 0)
        _LAST_SKIP[signature] = {"ts": now, "n": 1}
        rec = {"ts": round(now, 1), "stage": str(stage)[:40], "class": klass,
               "detail": str(detail or "")[:_DETAIL_MAX]}
        if not count_repeats:
            rec["count_repeats"] = False
        if skip_meta:
            rec["meta"] = skip_meta
        if chat_id is not None:
            rec["chat"] = str(chat_id)
        if n_prev > 1:
            # Начальное событие прошлого окна уже записано собственной строкой; переносим
            # только повторы, иначе каждое окно считает это событие второй раз.
            rec["prev_n"] = n_prev - 1
        SKIPS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with SKIPS_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _maybe_compact_skips()
    except Exception:
        log.debug("perception.note_skip не записал", exc_info=True)


def _maybe_compact_skips() -> None:
    try:
        lines = SKIPS_PATH.read_text(encoding="utf-8").splitlines()
        if len(lines) > 2 * SKIPS_KEEP:
            tmp = SKIPS_PATH.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(lines[-SKIPS_KEEP:]) + "\n", encoding="utf-8")
            tmp.replace(SKIPS_PATH)
    except Exception:
        log.debug("компакт пропусков не удался", exc_info=True)


def note_ambient(chat_id) -> None:
    """Фоновый групповой поток: среда, не пропуск. RAM-счётчик, персист раз в минуту."""
    try:
        day = praxis_time.day_key()
        d = _AMBIENT.setdefault(day, {})
        d[str(chat_id)] = d.get(str(chat_id), 0) + 1
        for stale in [k for k in _AMBIENT if k != day]:
            _AMBIENT.pop(stale, None)
        now = time.time()
        if now - _AMBIENT_FLUSHED["ts"] >= _AMBIENT_FLUSH_SEC:
            _AMBIENT_FLUSHED["ts"] = now
            st = dict(_state())
            st["ambient"] = {day: dict(d)}
            _save_state(st)
    except Exception:
        log.debug("perception.note_ambient не записал", exc_info=True)


def ambient_today() -> dict:
    day = praxis_time.day_key()
    ram = _AMBIENT.get(day) or {}
    disk = (_state().get("ambient") or {}).get(day) or {}
    out = dict(disk)
    for k, v in ram.items():
        out[k] = max(out.get(k, 0), v)
    return out


def recent_skips(n: int = 12) -> list[dict]:
    try:
        out = []
        for line in SKIPS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
        return out[-n:]
    except Exception:
        return []


def skip_record_count(rec: dict) -> int:
    """Multiplicity represented by one persisted row, including legacy retry storms."""
    # `moderation_priority` historically recorded every 0.5-second scheduler retry and
    # carried that raw tick count into prev_n.  Those ticks are one continuous deferral,
    # not thousands of decisions; old rows have no count_repeats marker, so stage is the
    # migration discriminator.  New non-counting producers mark themselves explicitly.
    if rec.get("count_repeats") is False or rec.get("stage") in {
        "moderation_priority", "cooldown",
    }:
        return 1
    try:
        return 1 + max(0, int(rec.get("prev_n") or 0))
    except (TypeError, ValueError):
        return 1


def skips_today() -> dict:
    """Счёт пропусков за сегодня по классам (по записям кольца; схлопнутые — по счётчику)."""
    # ⚠ Полночь ЕЁ суток, а не контейнера: граница «сегодня» уезжала на четыре часа.
    midnight = praxis_time.day_start().timestamp()
    acc: dict[str, int] = {}
    for rec in recent_skips(SKIPS_KEEP):
        if float(rec.get("ts") or 0) >= midnight:
            klass = rec.get("class", "?")
            acc[klass] = acc.get(klass, 0) + skip_record_count(rec)
    return acc


# --------------------------------------------------------------------------- #
#  наружу: тул, STATE, пульт
# --------------------------------------------------------------------------- #
@frame_language.pinned
def describe() -> str:
    lines = [frame_language.text('helper.perception.describe.411')]
    for row in effective():
        src = {"default": frame_language.text('helper.perception.describe.413'), "env": frame_language.text('helper.perception.describe.413.2')}.get(row["source"], row["source"])
        b = f" [{row['bounds'][0]}..{row['bounds'][1]}]" if "bounds" in row else ""
        why = f" — {row['reason']}" if row.get("reason") else ""
        lines.append(f"- {row['knob']} = {row['value']} ({src}){b}: {row['desc']}{why}")
    sk = skips_today()
    if sk:
        lines.append(frame_language.text('helper.perception.describe.419') + ", ".join(f"{k} {v}" for k, v in sorted(sk.items())))
    amb = ambient_today()
    if amb:
        total = sum(amb.values())
        lines.append(frame_language.text('helper.perception.describe.423', p0=f'{total}', p1=f'{len(amb)}'))
    lines.append(frame_language.text('helper.perception.describe.424'))
    return "\n".join(lines)


@frame_language.pinned
def skips_text(n: int = 12, *, chat_id=None, include_provenance: bool = True) -> str:
    recs = recent_skips(n)
    if chat_id is not None:
        recs = [r for r in recs if str(r.get("chat") or "") == str(chat_id)]
    if not recs:
        return frame_language.text('helper.perception.skips_text.435')
    lines = [frame_language.text('helper.perception.skips_text.436')]
    for r in recs:
        ts = _dt.datetime.fromtimestamp(float(r.get("ts") or 0)).strftime("%d.%m %H:%M")
        count = skip_record_count(r)
        extra = f" ×{count}" if count > 1 else ""
        meta = r.get("meta") if include_provenance and isinstance(r.get("meta"), dict) else {}
        provenance = []
        if meta.get("mode_set_by"):
            provenance.append(frame_language.text('helper.perception.skips_text.444', p0=f"{meta['mode_set_by']}"))
        if meta.get("mode_reason"):
            provenance.append(frame_language.text('helper.perception.skips_text.446', p0=f"{meta['mode_reason']}"))
        if meta.get("mode_until"):
            provenance.append(frame_language.text('helper.perception.skips_text.448', p0=f"{meta['mode_until']}"))
        lines.append(f"- {ts} {r.get('class')} · {r.get('stage')}{extra}"
                     + (frame_language.text('helper.perception.skips_text.450', p0=f"{r.get('chat')}") if r.get("chat") else "")
                     + (f" · {r.get('detail')}" if r.get("detail") else "")
                     + (f" · {'; '.join(provenance)}" if provenance else ""))
    return "\n".join(lines)


@frame_language.pinned
def state_line() -> str:
    """Строка для STATE: только если сегодня были пропуски или мои переопределения."""
    parts = []
    ov = _state().get("overrides") or {}
    if ov:
        parts.append(frame_language.text('helper.perception.state_line.461', p0=f'{len(ov)}'))
    sk = skips_today()
    if sk:
        parts.append(frame_language.text('helper.perception.state_line.464') + ", ".join(f"{k} {v}" for k, v in sorted(sk.items())))
    return "; ".join(parts)


@interface_language.localized
def panel_state() -> dict:
    skips = []
    for rec in reversed(recent_skips(20)):
        item = dict(rec)
        item["repeat_count"] = skip_record_count(rec)
        skips.append(item)
    return {"knobs": effective(), "skips": skips,
            "skips_today": skips_today(), "ambient_today": ambient_today()}
