"""Накопитель уведомлений: что случилось в другой комнате, пока агент занят другим (25.09, поток G).

Семантика — слово Егора (`desk-notes/УВЕДОМЛЕНИЯ-В-КАДРЕ-25.09.md`, одобрено 25.09):

  1. Пока идёт ход в одном чате, окно, задача или Пробуждение, в ДРУГОЙ комнате что-то
     происходит: упоминание, ответ на её сообщение, личка. Это ложится сюда, в накопитель.
  2. Первый показ — как непрочитанное («НОВОЕ»), блоком в её ближайшем вводе модели:
     следующая итерация тул-цикла или следующий ход любого окна/чата.
  3. Дальше — как прочитанное, компактно, но строка остаётся, пока не погаснет.
  4. Гаснет обычным ходом исходного чата: ход в этом чате НАЧАЛСЯ — его уведомления
     сняты (`clear_chat`). Нового тула нет, явного «подтвердить» нет.
  5. Уведомление — не будильник: отдельного хода не рождает, очередь и доставку не меняет.

Второй род записей — слова владельца в личке, пока живут её окна и будильники
(`owner_line`): каждое живое окно видит реплику один раз в своём следующем вводе и само
понимает, решение это или нет. Её собственная пометка `journal(decision=true)` даёт
`owner_decision` — такая строка держится в окне до его конца. Классификации по словам нет.

Приватность fail-closed: содержимое личек показывается только в кадре с владельческой
аудиторией (owner-DM, её окно к владельцу); в кадре публичной комнаты та же строка —
«кто и где», без «что». Без живого run блок не строится вовсе: аудитория неизвестна.

Файл — `memory/.state/notices.json`, запись атомарная (tmp + replace), потолок CAP
записей, старше TTL уходят. Блок в кадре живёт в изменчивом хвосте (последнее user-
сообщение), не в замороженном префиксе: кэш z.ai режется сообщениями, и хвост меняется
каждым ходом и так. Рычаг: PRAXIS_NOTICES=off.
"""
from __future__ import annotations

import frame_language

import json
import os
import logging
import threading
import time
import uuid
from pathlib import Path

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent.parent)
STATE_FILE = BASE / "memory" / ".state" / "notices.json"

_LOCK = threading.Lock()
log = logging.getLogger(__name__)

# Крючки хозяина модуля (agent ставит их при импорте): кому адресована реплика владельца.
# `live_window_runs()` — id живых нетерминальных прогонов видов окон; `pending_alarm_ids()`
# — id взведённых будильников (`tasks`). Без крючков запись ложится без адресатов, и её
# не увидит никто — честнее, чем показывать всем окнам двое суток (ревью 25.09, A10 F4).
live_window_runs = None
pending_alarm_ids = None

CAP = 200                 # потолок записей в накопителе
TTL_SEC = 48 * 3600       # старше двух суток — уходят
ROWS = 6                  # потолок строк блока; остальное — «…и ещё N»
GIST_CHARS = 120          # первые знаки чужой реплики в строке блока

ROOM_KINDS = ("mention", "reply", "name", "dm", "node")
OWNER_KINDS = ("owner_line", "owner_decision")
# Окна и будильники — кому адресованы слова владельца. Ход чата их не видит:
# владелец в своей личке и так в кадре, а в чужой комнате его слова — чужая приватность.
WINDOW_RUN_KINDS = ("task_window", "coding_window", "wake", "heartbeat")


def enabled() -> bool:
    return str(os.getenv("PRAXIS_NOTICES", "on") or "on").strip().lower() not in {
        "0", "off", "false", "no"}


# ─────────────────────────────────────────────── хранилище

def _load(*, strict=False) -> list[dict]:
    """Never overwrite unreadable state while committing a deferred selection."""
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except Exception:
        if strict:
            raise
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if strict and (not isinstance(items, list) or not all(isinstance(row, dict) for row in items)):
        raise ValueError('unreadable notice state during selection')
    return [row for row in (items or []) if isinstance(row, dict)]


def _save(items: list[dict]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Своё имя tmp на процесс: воркер Forge и раннер пишут файл каждый из своего процесса,
    # общий `notices.json.tmp` терялся на втором replace (A10 F5).
    tmp = STATE_FILE.with_name(f"{STATE_FILE.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps({"schema": "praxis.notices.v1", "items": items},
                              ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(STATE_FILE)


class _locked:
    """Замок на накопитель: поток + файл (fcntl там, где он есть). Внутри — load-modify-save.

    Два процесса (раннер и воркер Forge) правили один файл целиком; проигравший
    воскрешал снятые записи и терял чужие (A10 F5). Linux — fcntl, Windows — msvcrt
    (ревью V2 F7: воркер Forge есть и там); отказ замка — предупреждение, не тишина."""

    def __enter__(self):
        _LOCK.acquire()
        self._fh = None
        self._how = ""
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(STATE_FILE.with_suffix(".lock"), "a+")
            try:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
                self._how = "fcntl"
            except ImportError:
                # 25.09 (ревью V2 F7): на Windows второй процесс ЕСТЬ — воркер Forge
                # пишет тот же файл; замок — msvcrt, как у telegram_outbox.
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_LOCK, 1)
                self._how = "msvcrt"
        except (OSError, ImportError) as exc:
            log.warning("уведомления: межпроцессный замок не взят (%s) — только поток", exc)
            if self._fh is not None:
                self._fh.close()
            self._fh = None
        return self

    def __exit__(self, *exc):
        try:
            if self._fh is not None:
                try:
                    if self._how == "fcntl":
                        import fcntl
                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
                    elif self._how == "msvcrt":
                        import msvcrt
                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
                self._fh.close()
        finally:
            _LOCK.release()
        return False


def _prune(items: list[dict], now: float) -> list[dict]:
    fresh = [row for row in items if float(row.get("ts") or 0) >= now - TTL_SEC]
    return fresh[-CAP:]


def _clip(text, limit: int = GIST_CHARS) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _hhmm(ts: float) -> str:
    try:
        import praxis_time
        return praxis_time.local_from(float(ts)).strftime("%H:%M")
    except Exception:
        return time.strftime("%H:%M", time.localtime(float(ts)))


def _put(record: dict, *, dedup: str) -> dict | None:
    """Положить запись; дубль по `dedup` не кладётся второй раз (возвращается None)."""
    now = float(record.get("ts") or time.time())
    with _locked():
        items = _prune(_load(), now)
        if dedup and any(row.get("dedup") == dedup for row in items):
            return None
        record = dict(record, id=record.get("id") or f"ntc-{uuid.uuid4().hex[:10]}",
                      dedup=dedup, shown_first_at=None, shown_runs={})
        items.append(record)
        _save(items[-CAP:])
    return record


# ─────────────────────────────────────────────── запись событий

def note_incoming(*, kind: str, chat_id, chat_title: str, who: str, message_id,
                  gist: str, private: bool, ts: float | None = None,
                  is_owner_dm: bool = False) -> dict | None:
    """Событие комнаты: упоминание / ответ / имя / личка. Дедуп по (chat_id, message_id).

    `is_owner_dm` — реплика владельца в личке: кроме события комнаты кладётся и
    `owner_line` для её живых окон и будильников (см. шапку модуля).
    """
    if not enabled():
        return None
    kind = str(kind or "").strip()
    if kind not in ROOM_KINDS:
        return None
    now = float(ts) if ts else time.time()
    chat = str(chat_id if chat_id is not None else "")
    mid = str(message_id if message_id is not None else "")
    record = {
        "kind": kind, "ts": now, "chat_id": chat, "chat_title": _clip(chat_title, 60),
        "who": _clip(who, 40), "message_id": mid, "gist": _clip(gist), "private": bool(private),
        "owner": bool(is_owner_dm),
    }
    out = _put(record, dedup=f"room:{chat}:{mid or int(now * 1000)}")
    if is_owner_dm:
        note_owner_line(gist, chat_id=chat, message_id=mid, ts=now, who=who)
    return out


def note_owner_line(text: str, *, chat_id, message_id, ts: float | None = None,
                    who: str = "владелец") -> dict | None:
    """Реплика владельца в личке — каждому живому окну и будильнику, один раз."""
    if not enabled():
        return None
    now = float(ts) if ts else time.time()
    chat = str(chat_id if chat_id is not None else "")
    mid = str(message_id if message_id is not None else "")
    for_runs, for_alarms = _owner_line_addressees()
    if not for_runs and not for_alarms:
        return None   # некому: новые окна прочитают дневник и ЛС сами
    return _put({"kind": "owner_line", "ts": now, "chat_id": chat, "chat_title": "ЛС",
                 "who": _clip(who, 40), "message_id": mid, "gist": _clip(text),
                 "private": True, "for_runs": for_runs, "for_alarms": for_alarms},
                dedup=f"owner:{chat}:{mid or int(now * 1000)}")


def _owner_line_addressees() -> tuple[list[str], list[str]]:
    """Кому адресована реплика владельца прямо сейчас: живые окна и взведённые будильники."""
    runs: list[str] = []
    alarms: list[str] = []
    try:
        if callable(live_window_runs):
            runs = [str(x) for x in (live_window_runs() or ()) if str(x)]
    except Exception:
        runs = []
    try:
        if callable(pending_alarm_ids):
            alarms = [str(x) for x in (pending_alarm_ids() or ()) if str(x)]
    except Exception:
        alarms = []
    return runs[:50], alarms[:50]


def bind_alarm_run(alarm_id, run_id) -> int:
    """Будильник проснулся прогоном: строки владельца, адресованные будильнику, теперь
    адресованы этому прогону. Возвращает число перепривязанных записей."""
    alarm = str(alarm_id or "")
    run = str(run_id or "")
    if not alarm or not run or not enabled():
        return 0
    changed = 0
    with _locked():
        items = _load()
        for row in items:
            if row.get("kind") != "owner_line":
                continue
            alarms = row.get("for_alarms") if isinstance(row.get("for_alarms"), list) else []
            if alarm in alarms:
                runs = row.get("for_runs") if isinstance(row.get("for_runs"), list) else []
                if run not in runs:
                    runs.append(run)
                    row["for_runs"] = runs
                    changed += 1
        if changed:
            _save(items)
    return changed


def note_owner_decision(text: str, *, run_id: str = "", ts: float | None = None) -> dict | None:
    """Её пометка: запись в дневник с decision=true. Держится в окне до его конца."""
    if not enabled():
        return None
    now = float(ts) if ts else time.time()
    return _put({"kind": "owner_decision", "ts": now, "chat_id": "", "chat_title": "дневник",
                 "who": "владелец", "message_id": "", "gist": _clip(text, 200),
                 "private": True, "from_run": str(run_id or "")},
                dedup=f"decision:{int(now * 1000)}:{uuid.uuid4().hex[:6]}")


def note_node(*, task_id: str, unit_id: str, status: str, goal: str = "",
              origin_chat: str = "", ts: float | None = None, run_id: str = "",
              work_ref: str = "", audience: str = "owner",
              result_ref: dict | str | None = None) -> dict | None:
    """Completion fact + stable work/result links, not a generated note summary.

    Audience comes from the producer's captured authority, not result prose.
    Missing legacy authority is owner-private. Dedup remains by task/unit.
    """
    if not enabled():
        return None
    import authored_notes
    audience = authored_notes.note_audience(audience, chat_id=str(origin_chat or ""))
    identity = {"task_id": str(task_id), "unit_id": str(unit_id),
                "run_id": str(run_id or ""), "work_ref": work_ref}
    reference = authored_notes.notice_work_reference(identity)
    if not reference:
        raise ValueError("completion work_ref contradicts its stable identity")
    now = float(ts) if ts else time.time()
    gist = f"узел {unit_id} задачи {task_id} закончил: {status}"
    if goal:
        gist += f" — {_clip(goal, 60)}"
    return _put({"kind": "node", "ts": now, "chat_id": str(origin_chat or ""),
                 "chat_title": "Forge", "who": str(unit_id), "message_id": "",
                 "gist": _clip(gist, 160), "private": audience == "owner",
                 **identity, "work_ref": reference, "audience": audience,
                 "status": str(status), "result_ref": result_ref or {}},
                dedup=f"node:{task_id}:{unit_id}")


def project_node(row: dict, *, owner: bool = False, chat_id: str = "",
                 audience: str = "") -> dict:
    """Consumer projection: private text AND private locators stay off public/paired views.

    Re-evaluate persisted admission on every read; no copied note survives a
    restart into a different audience. The raw pending() ledger is internal.
    """
    import authored_notes
    if not authored_notes.visible(row, owner=owner, chat_id=chat_id, audience=audience):
        return {"kind": "node", "ts": row.get("ts"), "status": row.get("status", ""),
                "redacted": True}
    out = {key: row[key] for key in (
        "kind", "ts", "status", "task_id", "unit_id", "run_id", "work_ref",
        "audience", "chat_id", "gist", "result_ref") if key in row}
    out["authored_note"] = authored_notes.for_notice(
        BASE, row, owner=owner, chat_id=chat_id, audience=audience)
    return out


def clear_chat(chat_id) -> int:
    """Ход в этом чате начался — его комнатные уведомления сняты. Слова владельца
    (`owner_*`) не трогаются: они адресованы окнам, а не ходу чата."""
    chat = str(chat_id if chat_id is not None else "")
    if not chat:
        return 0
    with _locked():
        items = _load()
        keep = [row for row in items
                if not (row.get("kind") in ROOM_KINDS and str(row.get("chat_id")) == chat)]
        removed = len(items) - len(keep)
        if removed:
            _save(keep)
    return removed


def pending(now: float | None = None) -> list[dict]:
    """Живые записи (для стендов и читалок состояния)."""
    now = float(now or time.time())
    with _locked():
        return _prune(_load(), now)


# ─────────────────────────────────────────────── блок в кадре


@frame_language.pinned
def _node_gist(row: dict) -> str:
    # Render only this producer's exact typed prefix. Unknown/edited evidence
    # and the authored goal tail stay literal; the stored ledger is untouched.
    gist = str(row.get('gist') or '')
    if not all(isinstance(row.get(key), str) and row[key] for key in ('task_id','unit_id','status')):
        return gist
    prefix = f"узел {row['unit_id']} задачи {row['task_id']} закончил: {row['status']}"
    if not gist.startswith(prefix) or gist[len(prefix):] and not gist[len(prefix):].startswith(' — '):
        return gist
    return frame_language.text('notices.node_gist',unit=row['unit_id'],task=row['task_id'],
                               status=row['status']) + gist[len(prefix):]

@frame_language.pinned
def _line(row: dict, *, owner_context: bool, fresh: bool, chat_id: str = "",
          audience: str = "") -> str:
    mark = frame_language.text('owned.notices.7cef71deafa1') if fresh else frame_language.text('owned.notices.55e4a0b75667')
    when = _hhmm(row.get("ts") or 0)
    kind = row.get("kind")
    who = row.get("who") or "?"
    where = row.get("chat_title") or row.get("chat_id") or "?"
    gist = row.get("gist") or ""
    if kind == "node":
        node = project_node(row, owner=owner_context, chat_id=chat_id, audience=audience)
        if node.get("redacted"):
            return frame_language.text('owned.notices.74750e2dcd7a', v0=mark, v1=when)
        if not fresh:
            mark = frame_language.text('notices.details')
        lines = [f"• {mark}  {_node_gist(row)}, {when}"]
        if node.get("authored_note"):
            lines.append(node["authored_note"])
        if node.get("result_ref"):
            lines.append(frame_language.text('notices.result_prefix') + json.dumps(
                node["result_ref"], ensure_ascii=False, sort_keys=True))
        return "\n".join(lines)
    if kind == "owner_decision":
        return frame_language.text('owned.notices.55ae0f21136d', v0=mark, v1=when, v2=gist)
    if kind == "owner_line":
        if owner_context:
            return frame_language.text('owned.notices.340c43fbfc3d', v0=mark, v1=when, v2=gist)
        return frame_language.text('owned.notices.98579406841e', v0=mark, v1=when)
    what = {"mention": frame_language.text('owned.notices.21750f7c9585'), "reply": frame_language.text('owned.notices.ad46f083a0f0'),
            "name": frame_language.text('owned.notices.316e1e3f8f73'), "dm": frame_language.text('owned.notices.0c5631d3f117')}.get(kind, kind)
    place = frame_language.text('owned.notices.49f1a1128f5a') if kind == "dm" else where
    if not owner_context:
        # Чужая комната достаётся только там, где она своя, либо в owner-аудитории — то же
        # правило, что у recall (A10 F2): вне её — кто и где, не что. Узлы Forge несут
        # заказ владельца в gist — тоже только владельческой аудитории.
        return f"• {mark}  {place} · {who} — {what}, {when}"
    return f"• {mark}  {place} · {who} — {what}, {when}: «{gist}»"


def _mark_shown(items, ids, run_id, details, now):
    for row in items:
        if row.get('id') not in ids:
            continue
        runs = row.setdefault('shown_runs', {})
        runs[run_id] = int(runs.get(run_id) or 0) + 1
        if row.get('shown_first_at') is None:
            row['shown_first_at'] = now
        if row['id'] in details and row.get('shown_detail_at') is None:
            row['shown_detail_at'] = now
    _save(items)


@frame_language.pinned
def block_for_input(*, run_id: str, run_kind: str, chat_id, owner_context: bool,
                    busy_label: str = "", mid_turn: bool = False,
                    now: float | None = None, window: bool | None = None,
                    audience: str = "", defer_marks: list | None = None) -> str:
    """Текст блока для ЭТОГО ввода модели или '' — и пометка «показано» в накопителе.

    run_id/run_kind — живой run (без него не зовут: fail-closed на аудиторию);
    chat_id — чат текущего хода (его собственные события не показываются: ход их и снял);
    owner_context — владельческая аудитория (содержимое личек видно);
    mid_turn — итерация тул-цикла: только то, чего этот run ещё не видел;
    window — это её собственный ход (окно, пробуждение, пульс); None = по виду run.
    defer_marks — для необязательного яруса: подтвердить только после отбора.
    """
    if not enabled() or not run_id:
        return ""
    now = float(now or time.time())
    chat = str(chat_id if chat_id is not None else "")
    if window is None:
        window = str(run_kind or "") in WINDOW_RUN_KINDS
    with _locked():
        items = _prune(_load(), now)
        rows: list[tuple[dict, bool]] = []
        read_nodes = []
        details = set()
        for row in items:
            kind = row.get("kind")
            shown_runs = row.get("shown_runs") if isinstance(row.get("shown_runs"), dict) else {}
            seen_here = int(shown_runs.get(run_id) or 0)
            if kind in OWNER_KINDS:
                if not window or (kind == 'owner_decision' and not owner_context):
                    continue
                if kind == "owner_line":
                    if seen_here:
                        continue      # окно видело один раз — ушло из этого окна
                    for_runs = row.get("for_runs") if isinstance(row.get("for_runs"), list) else None
                    if for_runs is not None and run_id not in for_runs:
                        continue      # адресована окнам, жившим в момент реплики (F4)
                fresh = seen_here == 0 if kind == "owner_line" else row.get("shown_first_at") is None
            elif kind in ROOM_KINDS:
                if chat and str(row.get("chat_id")) == chat:
                    continue          # своя комната: ход её и снимает
                if window and kind == "dm" and row.get("owner"):
                    continue          # реплика владельца в ЛС окну уже пришла строкой владельца (F7)
                fresh = row.get("shown_first_at") is None   # НОВОЕ — по записи, не по run (F6)
                if kind == 'node':
                    import authored_notes
                    # Seeing an abbreviated public line is not seeing the private
                    # completion. Check the same effective audience as project_node.
                    visible = authored_notes.visible(row, owner=owner_context, chat_id=chat,
                                                     audience=audience)
                    if not fresh and (not visible or row.get('shown_detail_at') is not None):
                        if not mid_turn:
                            read_nodes.append(row)
                        continue
                    if visible:
                        details.add(row['id'])
            else:
                continue
            if mid_turn and seen_here and kind != 'node':
                continue              # посреди хода — только новое для этого run
            rows.append((row, bool(fresh)))
        if not rows and not read_nodes:
            return ""
        # Fresh events first, unseen completion details before repeated room lines.
        rows.sort(key=lambda pair: (0 if pair[1] else 1 if pair[0]['kind'] == 'node' else 2,
                                    -float(pair[0].get('ts') or 0)))
        shown, rest = rows[:ROWS], rows[ROWS:]
        if shown:
            ids = {row['id'] for row, _ in shown}
            if defer_marks is None:
                _mark_shown(items, ids, run_id, details, now)
            else:
                def selected():
                    # A second reader may have cleared a chat or added new
                    # events after preview. Never save the old snapshot.
                    with _locked():
                        _mark_shown(_prune(_load(strict=True), now), ids, run_id, details, now)
                defer_marks.append(selected)
    history = ''
    if read_nodes:
        if (not owner_context and len(read_nodes) == 1 and not shown
                and not authored_notes.visible(read_nodes[0], owner=False, chat_id=chat,
                                               audience=audience)):
            history = _line(read_nodes[0], owner_context=False, fresh=False,
                            chat_id=chat, audience=audience)
        else:
            history = frame_language.text('notices.history.owner' if owner_context else 'notices.history',
                                          count=len(read_nodes))
    if not shown:
        return history
    head = frame_language.text('owned.notices.41170ef68ba9') + (f" ({busy_label})" if busy_label else "") + ":"
    if mid_turn:
        head = frame_language.text('owned.notices.8bc61b1a4ec2')
    lines = [head] + [_line(row, owner_context=owner_context, fresh=fresh,
                           chat_id=chat, audience=audience)
                      for row, fresh in shown]
    if rest:
        by_place: dict[str, int] = {}
        for row, _fresh in rest:
            place = (frame_language.text('owned.notices.49f1a1128f5a') if row.get("kind") in ("dm", "owner_line") else
                     str(row.get("chat_title") or row.get("chat_id") or "?"))
            by_place[place] = by_place.get(place, 0) + 1
        spread = ", ".join(frame_language.text('owned.notices.8ac4e8f58f68', v0=n, v1=place) for place, n in by_place.items())
        lines.append(frame_language.text('owned.notices.451129d85b88', v0=len(rest), v1=spread))
    lines.append(frame_language.text('notices.not_trigger'))
    if history:
        lines.append(history)
    return "\n".join(lines)


@frame_language.pinned
def state_line() -> str:
    """Одна строка для читалок состояния: сколько ждёт и где."""
    rows = pending()
    if not rows:
        return ""
    by_kind: dict[str, int] = {}
    for row in rows:
        by_kind[str(row.get("kind"))] = by_kind.get(str(row.get("kind")), 0) + 1
    return frame_language.text('owned.notices.9576d46deb14') + ", ".join(f"{k} {n}" for k, n in sorted(by_kind.items()))
