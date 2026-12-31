# -*- coding: utf-8 -*-
"""Окно Frame как транспорт агента: тот же шов, на котором висит Telethon.

`agent._TELETHON` — обычный словарь вызываемых, который живой раннер наполняет на
старте (mtproto_runner: reply, send_message, read_chat, get_id, transport_state…).
Ни одна её рука не знает, кто там лежит: она зовёт «отправить» и получает расписку.
Значит десктопный продукт не нуждается ни в одной правке её кода — он просто кладёт
в этот словарь свои функции. Это тот же приём, что труба `praxis.desk.v1` для
оболочки: один шов, за которым может стоять что угодно.

Что здесь есть по-настоящему:
  * доставка её реплики в окно (архив комнаты + событие жизни + расписка ей);
  * чтение своей же комнаты (`read_context`, `read_chat`, поиск по переписке);
  * честный отказ на адресатов, которых в этом продукте нет.

Чего здесь НЕТ и почему: крючки Telegram-специфики (вступить в чат, реакции, аватар,
модерация, telegram_account) НЕ регистрируются. Её тулы на отсутствующем крючке
отвечают «Telegram-мост сейчас недоступен» — это правда об этом продукте, и она
лучше, чем заглушка, которая делает вид, что действие состоялось.
"""
from __future__ import annotations

import datetime as dt
from collections import OrderedDict
import hashlib
import json
import logging
import os
import stat
import threading
import time
import uuid
from pathlib import Path

log = logging.getLogger("frame.transport")

# Реестр комнат окна — чистый модуль канала (deskd/rooms.py, без зависимостей):
# один и тот же для канала и харнесса, чтобы имена и ключи не разъезжались.
import sys as _sys
_APP_DIR = str(Path(__file__).resolve().parent.parent)
if _APP_DIR not in _sys.path:
    _sys.path.append(_APP_DIR)
from deskd import rooms  # noqa: E402

# Комнаты окна (задача A §3; те же значения в ui-kit/contract.json, сверка —
# tests/t_contract.py). Ключ комнаты = имя потока = имя файла архива
# `memory/groups/<ключ>.jsonl`: без двоеточий и пробелов. Комната по умолчанию
# `window` зовётся именем агента и не удаляется; новые — `window-<8 hex>`.
ROOM_DEFAULT = rooms.ROOM_DEFAULT
ROOM_PATTERN = rooms.ROOM_PATTERN
ROOM_ARCHIVE_DIR = rooms.ROOM_ARCHIVE_DIR
ROOM_LEGACY = rooms.ROOM_LEGACY      # надгробие ключа до 10.09.2026, см. deskd/rooms.py
is_room = rooms.is_room


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
# Positive archive membership only, tied to exact current bytes' file generation.
# Restart, append, truncation and replacement return to the canonical scan.
_INCOMING_SEEN = OrderedDict()
_INCOMING_SEEN_GUARD = threading.Lock()


def _archive_generation(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _report_generation(path, stream=None):
    """The exact local archive, not a file reached via a moved link or open handle."""
    for item in (path.parent.parent, path.parent, path):
        st = item.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, 'st_file_attributes', 0) & 1024:
            raise ValueError('Redirected report archive')
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError('Invalid report archive')
    if stream is not None and not os.path.samestat(st, os.fstat(stream.fileno())):
        raise ValueError('Replaced report archive')
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _inspect_media(archive, room, key, text, media_path, media_kind):
    """Recovery needs a unique receipt in an intact owner archive, not a tolerant tail."""
    before = _report_generation(archive)
    mid, found = rooms.delivery_id(key), None
    with archive.open('rb') as source:
        if _report_generation(archive, source) != before:
            raise ValueError('Changed media archive')
        for line in source:
            if not line.endswith(b'\n'):
                raise ValueError('Unfinished media archive line')
            if not line.strip():
                continue
            row = json.loads(line.decode('utf-8'), object_pairs_hook=rooms._unique_fields,
                             parse_constant=rooms._invalid_number)
            if not isinstance(row, dict):
                raise ValueError('Invalid media archive line')
            if row.get('delivery_key') != key and row.get('message_id') != mid:
                continue
            # Validate media separately, then the common owner receipt fields.
            envelope = row.copy()
            if (found is not None or envelope.pop('media_path', None) != media_path
                    or envelope.pop('media_kind', None) != media_kind
                    or not rooms.report_entry(envelope, room, key, text)):
                raise ValueError('Conflicting archive receipt')
            found = row
        if _report_generation(archive, source) != before:
            raise ValueError('Changed media archive')
    return found


def _remember_incoming(key, generation):
    if generation is None:
        return
    with _INCOMING_SEEN_GUARD:
        _INCOMING_SEEN[key] = generation
        _INCOMING_SEEN.move_to_end(key)
        if len(_INCOMING_SEEN) > 256:
            _INCOMING_SEEN.popitem(last=False)


def _append_jsonl(path: Path, row: dict, *, incoming_source_id: str = "") -> bool:
    """Одна строка в архив комнаты — под тем же замком, что и квитанции.

    ⚠ Здесь замка не было (ревью 06.09, §5): поток приёма бота (`Rooms.record`)
    и главный поток руннера (`Desk.archive`, ответ на границе) дописывают один
    `groups/<комната>.jsonl`, и две строки могли склеиться в одну битую — окно
    её пропускает молча, а лента модели теряет реплику. Строка собирается ДО
    захвата замка. Для входящей со stable source_id под тем же замком сверяем
    архив перед записью; иначе recovery дублирует уже воспринятую записку.
    Возвращает True только при добавлении строки.
    """
    line = json.dumps(row, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    terminated = True
    with _path_lock(path):
        # Recovery may perceive the same inbox note again before its turn is
        # checkpointed/ACKed. An incomplete-turn banner for that input has
        # its own key; actual outbound messages still use delivery receipts.
        # Check AND append share the writer's lock. Quiet retry polls reuse a
        # positive finding only while the exact file generation is unchanged.
        notice_id = row.get('incomplete_note_id')
        if incoming_source_id or notice_id:
            key = (str(path), incoming_source_id, notice_id)
            generation = _archive_generation(path)
            with _INCOMING_SEEN_GUARD:
                known = _INCOMING_SEEN.get(key)
            if generation is not None and known == generation:
                return False
            try:
                with path.open(encoding="utf-8", errors="replace") as src:
                    for existing in src:
                        terminated = existing.endswith('\n')
                        try:
                            saved = json.loads(existing)
                        except ValueError:
                            continue  # retain legacy/malformed rows unchanged
                        if not isinstance(saved, dict):
                            continue
                        if ((incoming_source_id and not saved.get('outgoing')
                             and saved.get('source_id') == incoming_source_id)
                                or (notice_id and saved.get('system') and saved.get('outgoing')
                                    and saved.get('incomplete_note_id') == notice_id)):
                            _remember_incoming(key, generation)
                            return False
            except FileNotFoundError:
                pass
        with path.open("a", encoding="utf-8", newline="\n") as sink:
            # A process can die halfway through the preceding write. Never
            # glue the recovered event to the incomplete JSON fragment.
            sink.write(line if terminated else '\n' + line)
            sink.flush()
            if row.get('kind') == 'update' and incoming_source_id:
                os.fsync(sink.fileno())
        if incoming_source_id or notice_id:
            _remember_incoming(key, _archive_generation(path))
    return True


def _path_lock(path: Path) -> threading.Lock:
    """Замок на файл в пределах процесса: два потока не публикуют один файл разом."""
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


def _write_json(path: Path, data: dict) -> None:
    """Атомарная запись квитанции. Временное имя — СВОЁ у каждого писателя.

    ⚠ Здесь стояло `".tmp-" + path.name` — одно имя на всех. Писателей у одного
    файла двое и больше (поток приёма botapi и главный поток руннера пишут
    group_context/<комната>.json на каждом сообщении; heartbeat и _set_busy пишут
    .reader.json), и они затирали чужой недописанный файл: замер 4404 провала
    os.replace и 535 опубликованных БИТЫХ json за 4 секунды. Битая квитанция
    читателя = окно объявляет живой руннер мёртвым и предлагает перезапуск.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".tmp-{os.getpid()}-{threading.get_ident()}-{path.name}")
    with _path_lock(path):
        _publish(tmp, path, data)


def _publish(tmp: Path, path: Path, data: dict) -> None:
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                       encoding="utf-8", newline="\n")
        # На Windows os.replace отказывает (WinError 5/32), пока файл открыт
        # читателем — а читателей у квитанций двое (окно и телефон) и они
        # опрашивают их постоянно. Короткие повторы, потом честная ошибка наверх.
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.03)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _registry(tree: Path, stream: str, archive: Path, *,
              participants: int = 2, topics: int = 0, title: str = "") -> None:
    """Реестр комнаты для окна: сколько сообщений, когда последнее.

    ⚠ Две правки против прежней версии.
      1. Ошибка чтения архива писала В РЕЕСТР НОЛЬ поверх верных чисел: окно
         показывало комнату с нулём сообщений и роняло её в конец списка. Теперь
         при ошибке реестр не трогается вовсе — прежние числа честнее нуля.
      2. Счёт шёл полным перечитыванием файла на КАЖДОМ сообщении. Считаем
         приращением от прошлой расписки, а перечитываем только когда сверить
         не с чем (первая запись, файл усох, реестра нет).
    """
    try:
        stat = archive.stat()
    except OSError as exc:
        log.warning("реестр комнаты %s не обновлён (архив не читается): %s", stream, exc)
        return
    path = tree / "memory" / ".state" / "group_context" / (str(stream) + ".json")
    prev: dict = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            prev = loaded
    except (OSError, ValueError):
        prev = {}
    count = -1
    try:
        if prev.get("archive") and int(prev.get("archive_size") or 0) < stat.st_size:
            count = int(prev.get("message_count") or 0) + 1
    except (TypeError, ValueError):
        count = -1
    if count < 0:
        try:
            with archive.open(encoding="utf-8", errors="replace") as src:
                count = sum(1 for _ in src)
        except OSError as exc:
            log.warning("реестр комнаты %s не обновлён: %s", stream, exc)
            return
    try:
        _write_json(path, {**prev, "title": title or prev.get("title", ""), "peer_id": str(stream),
                           "archive": "memory/groups/" + str(stream) + ".jsonl",
                           "message_count": count,
                           "participant_count": int(participants),
                           "topic_count": int(topics),
                           "archive_mtime_ns": stat.st_mtime_ns,
                           "archive_size": stat.st_size})
    except OSError as exc:
        log.warning("реестр комнаты %s не записался: %s", stream, exc)


class Desk:
    """Одна комната продукта: разговор владельца с ней в окне."""

    def __init__(self, tree: Path, stream: str, speaker: str, title: str,
                 memory_life=None, agent_name: str = "Агент"):
        self.tree = Path(tree)
        self.stream = str(stream)
        self.speaker = str(speaker)
        self.title = str(title)
        self.agent_name = str(agent_name)
        self._life = memory_life
        self.sent: list[str] = []          # что ушло рукой в ЭТОМ ходе
        self.last_delivery_id = ''
        self.last_delivery_key = ''

    # ------------------------------------------------------------- запись
    def archive(self, text: str, *, outgoing: bool, now: dt.datetime | None = None,
                sender: str = "", system: bool = False, kind: str = "",
                media_path: str = "", media_kind: str = "", source_id: str = "",
                display_notice: dict | None = None) -> None:
        """Лента комнаты в её формате: memory/groups/<поток>.jsonl + реестр состояния.

        Окно читает комнаты именно отсюда (deskd.readers.chats/chat_tail).

        ⚠ Здесь стояло обещание «а её `group_context` — из того же архива, один файл
        на обоих читателей». Оно неверно: её `group_context` читает
        `memory/groups/<слаг>/archive.jsonl` (live/group_context.py:104), то есть
        ДРУГОЙ путь. Обещание снято; сама рука честно отвечает про эту комнату через
        подмену в `install` ниже.

        `sender_name` пишется и у ИСХОДЯЩИХ строк: имя агента правится в настройках,
        а без подписи в строке вся прошлая переписка задним числом становилась
        сказанной новым именем — и в окне, и в ленте, которую читает модель.
        """
        stamp = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
        if display_notice is not None:
            from localharness.product_notices import validate
            if not system:raise ValueError('Product notice requires a system row')
            display_notice=validate(display_notice)
        row = {"timestamp": stamp, "outgoing": bool(outgoing), "text": str(text),
               "sender_name": (self.agent_name if outgoing else (sender or self.speaker)),
               'source_audience': {'chat': self.stream, 'is_dm': True, 'owner': True}}
        if source_id:
            row["source_id"] = str(source_id)
        # Вложение — ПУТЁМ ОТ ДЕРЕВА и видом, а не строкой в тексте. Окно по этим
        # двум полям рисует проигрыватель, канал по первому отдаёт байты, и ни
        # одно из двух не разбирает человеческую фразу «[файл] имя — путь».
        if media_path:
            row["media_path"] = str(media_path)
            row["media_kind"] = str(media_kind or "file")
            from deskd import artifacts
            row.update(artifacts.metadata(self.tree, str(media_path)))
        if system:
            # Служебная плашка продукта, а не слово агента: окно её показывает,
            # память жизни (и значит кадр модели) её не получает. `kind` — вид
            # плашки для окна: "silence" (молчание/ход без слова, серым),
            # пусто — тревога (⚠/⏸), как раньше.
            row["system"] = True
            if display_notice is not None:
                row['display_notice']=display_notice
                if display_notice['kind'] == 'turn_incomplete' and str(source_id).startswith('note:'):
                    row['incomplete_note_id'] = row.pop('source_id')
            if kind:
                row["kind"] = str(kind)
        archive = self.tree / "memory" / "groups" / (self.stream + ".jsonl")
        if _append_jsonl(archive, row, incoming_source_id=(
                str(source_id) if source_id and not outgoing else "")):
            _registry(self.tree, self.stream, archive)

    def life(self, text: str, *, direction: str, actor: str, source_id: str,
             now: dt.datetime | None = None, required: bool = False) -> None:
        """Реплика — событие жизни (kind=conversation_message) в ЕЁ памяти дерева.

        Так же, как это делает живой транспорт: восприятие пишет память, кадр читает
        горячий слой. Без этого разговор жил бы только в архиве комнаты, а её кадр
        собирался бы из пустоты.
        """
        if self._life is None:
            if required:
                raise RuntimeError('Update event is waiting for life memory')
            return
        if direction == "out" and text == "":
            return
        # A committed Window delivery already has its own receipt. A failure
        # to mirror it must not turn it back into an unsent message. Incoming
        # notes have no such receipt: a SQL writer must confirm admission.
        runtime = getattr(self._life, 'forks_runtime', None)
        enrolled = direction == 'in' and runtime is not None and runtime.active() is not None
        moment = now or dt.datetime.now(dt.timezone.utc)
        try:
            record = self._life.record_message(
                self.stream, text, actor=actor, direction=direction, source="window",
                source_id=source_id, is_dm=True, ts=moment.timestamp(),
                dedupe_key=f"window:{source_id}:{direction}")
            if enrolled and not record:
                raise RuntimeError('Missing Window Life receipt')
        except Exception:
            if required or enrolled:
                raise
            log.exception("событие жизни не записалось (ход продолжается)")

    def retire_birth_note(self, sender: str, prefix: str | tuple[str, ...]) -> int:
        """Записка первого запуска — в служебную плашку, когда первый ход состоялся (1.2.3).

        Записку кладут обычной строкой от `sender`: первый ход читает её из ленты
        (`lines`). Дальше она там не нужна — и мешала: 27.09 у владельца длинный «паспорт»
        висел в чате окна первым сообщением, а агент на каждом ходу видел его в ленте
        как свежий. Здесь строка получает `system` и `kind="birth"`: лента модели её
        пропускает (память жизни её хранит), окно рисует короткой серой плашкой.
        -> сколько строк переписано.
        """
        archive = self.tree / "memory" / "groups" / (self.stream + ".jsonl")
        if not archive.exists():
            return 0
        with _path_lock(archive):
            try:
                raw = archive.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return 0
            out: list[str] = []
            changed = 0
            for line in raw:
                try:
                    row = json.loads(line)
                except ValueError:
                    out.append(line)
                    continue
                if (isinstance(row, dict) and not row.get("outgoing") and not row.get("system")
                        and str(row.get("sender_name") or "") == sender
                        and str(row.get("text") or "").startswith(prefix)):
                    row["system"] = True
                    row["kind"] = "birth"
                    out.append(json.dumps(row, ensure_ascii=False))
                    changed += 1
                else:
                    out.append(line)
            if not changed:
                return 0
            tmp = archive.with_name(f"{archive.name}.birth-{os.getpid()}.tmp")
            tmp.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")
            # Окно читает этот файл из своего процесса: на Windows подмена может
            # наткнуться на открытый дескриптор — несколько коротких повторов.
            for attempt in range(10):
                try:
                    os.replace(tmp, archive)
                    break
                except PermissionError:
                    if attempt == 9:
                        tmp.unlink(missing_ok=True)
                        raise
                    time.sleep(0.2)
        return changed

    # ------------------------------------------------------------- чтение
    def rows(self, limit: int = 200) -> list[dict]:
        archive = self.tree / "memory" / "groups" / (self.stream + ".jsonl")
        # ⚠ errors="replace" — не косметика. Строгий декодер бросал
        # UnicodeDecodeError (подкласс ValueError, а не OSError) мимо этого
        # except, и ОДИН битый байт в архиве глушил агента навсегда: каждое
        # следующее сообщение владельца съедалось падением хода, а окно
        # показывало чат целым — оно читает тот же файл с заменой.
        try:
            from .jsonl_tail import tail_lines
        except ImportError:
            from jsonl_tail import tail_lines
        lines = tail_lines(archive, limit)
        out = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def lines(self, limit: int = 200) -> list[str]:
        """Лента строками «Имя: текст» — тот же вид, в каком её видит живой раннер.

        Имя берётся ИЗ СТРОКИ архива, текущее — только для старых строк без него.
        Иначе переименование агента в настройках переписывало авторство всей
        прошлой переписки, включая ход, где он представился прежним именем.

        Обычные плашки интерфейса не попадают в ленту. Записка об установке
        адресована также агенту и остаётся входящей строкой от Hélène.
        """
        from localharness.dialogue_continuity import update_event
        out = []
        for row in self.rows(limit):
            if row.get("system") and not (self.stream == ROOM_DEFAULT and update_event(row)):
                continue
            who = str(row.get("sender_name") or "").strip() or (
                self.agent_name if row.get("outgoing") else self.speaker)
            text = str(row.get("text") or "").strip()
            if text:
                out.append(f"{who}: {text}")
        return out

    # ------------------------------------------------------------ доставка
    @staticmethod
    def delivery_id(key: str) -> str:
        return rooms.delivery_id(key)

    def deliver_once(self, text: str, *, key: str, media_path: str = "", media_kind: str = "",
                     reconcile_only: bool = False, authorize=None, strict_archive: bool = False,
                     on_report_generation=None) -> str:
        """Принять конкретную доставку один раз, даже после рестарта процесса.

        strict_archive: свежая попытка с обязательным маркером в authorize не может
        усыновить чужую запись или заново создать архив удалённой комнаты.
        Сверка после маркера требует единственную квитанцию для этой аудитории.
        """
        if not key:
            raise ValueError("delivery key must not be empty")
        body = str(text)
        now = dt.datetime.now(dt.timezone.utc)
        archive = self.tree / "memory" / "groups" / (self.stream + ".jsonl")
        message_id = self.delivery_id(key)
        new_only = strict_archive and not reconcile_only
        report = strict_archive and not media_path and not media_kind
        if new_only and authorize is None:
            raise ValueError('Archive delivery needs authorization')
        with _path_lock(archive):
            existing = None
            if report:
                from core.file_state import sync_directory
                before = _report_generation(archive)
                # A complete line can be visible even when the previous fsync
                # failed. Windows requires a writable handle for _commit; r+b
                # never creates, truncates or appends during reconciliation.
                with archive.open('r+b' if reconcile_only else 'rb') as source:
                    if _report_generation(archive, source) != before:
                        raise ValueError('Changed report archive')
                    state, existing = rooms.inspect_report(source, self.stream, key, body)
                    if state == 'conflict' or (new_only and existing is not None):
                        raise ValueError('Conflicting archive receipt')
                    if existing is not None:
                        os.fsync(source.fileno())
                        sync_directory(archive.parent)
                    if _report_generation(archive, source) != before:
                        raise ValueError('Changed report archive')
            elif strict_archive:
                existing = _inspect_media(archive, self.stream, key, body, media_path, media_kind)
                if new_only and existing is not None:
                    raise ValueError('Conflicting archive delivery')
            else:
                archive.parent.mkdir(parents=True, exist_ok=True)
            if not strict_archive and archive.exists():
                with archive.open(encoding='utf-8', errors='replace') as source:
                    for line in source:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("delivery_key") == key:
                            existing = row
                            break
            if existing is not None:
                if (existing.get("text") != body or existing.get("outgoing") is not True
                        or existing.get('media_path', '') != media_path
                        or existing.get('media_kind', '') != media_kind):
                    raise ValueError("delivery key already belongs to different content")
                if strict_archive and (existing.get('system') or existing.get('source_audience') != {
                        'chat': self.stream, 'is_dm': True, 'owner': True}):
                    raise ValueError('Archive audience mismatch')
                if reconcile_only and existing.get('message_id') != message_id:
                    raise ValueError('Archive receipt does not match the delivery key')
                message_id = existing["message_id"]
                now = dt.datetime.fromisoformat(existing["timestamp"])
            else:
                if reconcile_only:
                    raise ValueError('Missing archive receipt for a previous delivery attempt')
                from deskd import freeze
                if freeze.blocked(self.tree,self.stream):
                    raise ValueError("Room frozen")
                row = {"timestamp": now.isoformat(timespec="seconds"), "outgoing": True,
                       "text": body, "sender_name": self.agent_name,
                       "delivery_key": key, "message_id": message_id,
                       'source_audience': {'chat': self.stream, 'is_dm': True, 'owner': True}}
                if media_path:
                    from deskd import artifacts
                    path, error = artifacts.resolve(self.tree, media_path)
                    if path is None:
                        raise ValueError(error)
                    row.update(media_path=media_path, media_kind=media_kind,
                               **artifacts.metadata(self.tree, media_path))
                data = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
                opener = (lambda name, flags: os.open(name, flags & ~os.O_CREAT)) if new_only else None
                with open(archive, 'ab+', opener=opener) as sink:
                    if report and _report_generation(archive, sink) != before:
                        raise ValueError('Changed report archive')
                    if sink.tell():
                        sink.seek(-1, os.SEEK_END)
                        if sink.read(1) != b"\n":
                            data = b"\n" + data
                    if authorize is not None:
                        authorize()
                    if report and _report_generation(archive, sink) != before:
                        raise ValueError('Changed report archive')
                    sink.write(data)
                    sink.flush()
                    os.fsync(sink.fileno())
                    if report:
                        sync_directory(archive.parent)
                        sink.seek(before[2])
                        if (_report_generation(archive, sink)[2] != before[2] + len(data)
                                or sink.read(len(data)) != data):
                            raise ValueError('Unexpected report archive append')
            if report and on_report_generation is not None:
                # Windows can publish the final write timestamp on close. Bind
                # the generation here, before registry/life updates release us.
                observed = _report_generation(archive)
                if (observed != before if existing is not None else
                        observed[:3] != (*before[:2], before[2] + len(data))):
                    raise ValueError('Changed report archive')
                on_report_generation(observed)
        _registry(self.tree, self.stream, archive)
        self.life(body, direction="out", actor=self.agent_name, source_id=key, now=now)
        self.last_delivery_id, self.last_delivery_key = str(message_id), str(key)
        return str(message_id)

    def deliver(self, text: str, *, source_id: str = "", label: str = "",
                system: bool = False, kind: str = "", media_path: str = "", media_kind: str = "",
                display_notice: dict | None = None) -> str:
        """Её слово доехало до окна. Возвращаем расписку в том же виде, что транспорт.

        Расписка — не косметика: рука `reply` дописывает к ней подсказку про `end_turn`,
        а `send_message` отличает по типу отказ от квитанции. Пустая или невнятная
        расписка сделала бы её ход слепым к тому, состоялась ли отправка.

        `system=True` — плашка харнесса («⚠ ход не состоялся», «⏸ ход приостановлен»).
        ⚠ Раньше они шли этим же путём как ЕЁ СЛОВО: в память жизни ложилось, что
        агент сказал «⚠ ход не состоялся», и на следующем ходу модель читала это
        своей репликой (а recall — своей мыслью). Плашка теперь живёт только в
        окне: владелец её видит, память агента — нет.
        """
        now = dt.datetime.now(dt.timezone.utc)
        body = str(text or "")
        from deskd import freeze
        if not system and media_path and freeze.blocked(self.tree,self.stream):
            raise ValueError("Room frozen")
        if display_notice is not None and not system:
            raise ValueError('Product notice requires a system row')
        if not system and not media_path:
            message_id = self.deliver_once(body, key=source_id or ('window:' + uuid.uuid4().hex))
            self.sent.append(body)
            return f'Отправлено → {label or self.title} (окно Frame, id {message_id})'
        # A media caption and its Life mirror are the same delivery, even
        # when only the flat archive remains in the current Window tail.
        if not system and not source_id:
            source_id = 'deliver-' + uuid.uuid4().hex
        self.archive(body, outgoing=True, now=now, system=system, kind=kind,
                     source_id=(source_id if not system or (str(source_id).startswith('note:')
                                and (display_notice or {}).get('kind') == 'turn_incomplete') else ''),
                     media_path=media_path, media_kind=media_kind,display_notice=display_notice)
        if system:
            return f"Показано в окне → {label or self.title} (плашка продукта)"
        self.life(body, direction="out", actor=self.agent_name,
                  source_id=source_id, now=now)
        self.sent.append(body)
        # Канал назван в расписке НЕ для красоты: когда транспортов стало два, а
        # адресат один и тот же человек, безадресное «Отправила → владелец» позволило
        # ей честно поверить, что слово ушло в Telegram, когда оно легло в окно.
        return f"Отправлено → {label or self.title} (окно Frame, id {len(self.sent)})"


class Desks:
    """Комнаты окна: один `Desk` на ключ, память жизни — одна на всех.

    Задача A §3: без Telegram окно — основной канал, и одной комнаты мало.
    Реестр комнат (имена, создание, архив) ведёт канал (`deskd/rooms.py`);
    здесь — только чтение имён и ленивое рождение `Desk` под ключ. Имя комнаты
    перечитывается на каждом `get`: владелец переименовал в окне — следующий
    ход уже идёт с новым именем в кадре.
    """

    def __init__(self, tree: Path, speaker: str, title: str, memory_life=None,
                 agent_name: str = "Агент"):
        self.tree = Path(tree)
        self.speaker = str(speaker)
        self.title = str(title)            # имя продукта — подпись расписок
        self.agent_name = str(agent_name)
        self._life = memory_life
        self._by_key: dict[str, Desk] = {}
        self.default = self.get(ROOM_DEFAULT)

    def room_title(self, key: str) -> str:
        return rooms.title(self.tree, key, self.agent_name)

    def get(self, key: str) -> Desk:
        key = str(key or ROOM_DEFAULT)
        if not is_room(key):
            raise ValueError(f"не комната окна: {key!r}")
        desk = self._by_key.get(key)
        if desk is None:
            desk = Desk(self.tree, key, self.speaker, self.room_title(key),
                        memory_life=self._life, agent_name=self.agent_name)
            self._by_key[key] = desk
        else:
            desk.title = self.room_title(key)
        return desk

    def keys(self) -> list[str]:
        return [ROOM_DEFAULT] + sorted(k for k in rooms.load(self.tree) if k != ROOM_DEFAULT)

    def find(self, ref) -> "Desk | None":
        """Комната по ключу или по имени (без учёта регистра). None — не наша."""
        ref = str(ref or "").strip()
        if not ref:
            return None
        if is_room(ref) and (ref == ROOM_DEFAULT or ref in rooms.load(self.tree)
                             or rooms.archive_path(self.tree, ref).exists()):
            return self.get(ref)
        low = ref.lower()
        for key in self.keys():
            if self.room_title(key).lower() == low:
                return self.get(key)
        return None

    def current(self, agent_mod) -> Desk:
        """Комната текущего хода (по `_TURN_CHANNEL` дерева), иначе — по умолчанию."""
        try:
            ctx = agent_mod._TURN_CHANNEL.get()
        except Exception:
            ctx = None
        chat_id = str(getattr(ctx, "chat_id", "") or "") if ctx is not None else ""
        return self.get(chat_id) if is_room(chat_id) else self.default

    def listing(self) -> str:
        return ", ".join(f"«{self.room_title(k)}» ({k})" for k in self.keys())


def _honest_group_context(agent_mod, tree: Path) -> None:
    """Рука ориентирования в комнате не должна врать про этот продукт.

    Её `group_context` читает каноническую раскладку дерева —
    `memory/groups/<слаг>/archive.jsonl` (live/group_context.py:104), — а продукт
    пишет переписку одним файлом `memory/groups/<id>.jsonl`. В личке (в том числе
    в окне) рука честно отказывает сама («доступен только внутри текущей группы»),
    а вот в ГРУППЕ Telegram она отвечала «0 сообщений, 0 тем» о живой комнате и
    заводила рядом пустую карту MAP.md.

    Подменяем реализацию (тот же приём, что у песочницы с TOOL_IMPL): вместо
    выдуманного нуля — правда о раскладке и настоящее число сообщений.
    """
    impl = getattr(agent_mod, "TOOL_IMPL", None)
    if not isinstance(impl, dict) or "group_context" not in impl:
        return
    original = impl["group_context"]

    def _group_context(action: str = "context", query: str = "",
                       topic_id: int = 0, limit: int = 20) -> str:
        ctx = None
        try:
            ctx = agent_mod._TURN_CHANNEL.get()
        except Exception:
            ctx = None
        if ctx is None or getattr(ctx, "is_dm", True):
            return original(action=action, query=query, topic_id=topic_id, limit=limit)
        chat_id = str(getattr(ctx, "chat_id", "") or "")
        count = 0
        try:
            path = (Path(tree) / "memory" / ".state" / "group_context"
                    / (chat_id + ".json"))
            loaded = json.loads(path.read_text(encoding="utf-8"))
            count = int(loaded.get("message_count") or 0) if isinstance(loaded, dict) else 0
        except (OSError, ValueError, TypeError):
            count = 0
        # 03.12.2026: рука с именем read_chat у модели отсутствует (fetch_context и
        # read_chat — имена функций транспорта, не рук); ленту комнаты открывает
        # read_other_chat. Ориентир по теме и соседним темам стоит в начале хода
        # (room_orientation.py), карта комнаты этой рукой по-прежнему не строится.
        return ("Карты комнаты этим продукт не строит: переписка лежит одним архивом "
                f"memory/groups/{chat_id}.jsonl, а не в раскладке group_context. "
                f"Сообщений в комнате: {count}. Читай ленту рукой read_other_chat — "
                "она читает тот самый архив.")

    _group_context.__name__ = getattr(original, "__name__", "tool_group_context")
    _group_context.__doc__ = getattr(original, "__doc__", "")
    impl["group_context"] = _group_context


class _WindowWorkReply:
    """A durable reply to one verified owner input, not a second network outbox.

    The private case is saved first. The same run's WAL binds the guarded message
    and archive generation before append. A restart can confirm that exact receipt
    even after a withdrawal; a fresh append always needs fresh admission.
    """
    def __init__(self, agent, desks, ctx, execution):
        self.agent, self.ctx = agent, ctx
        self.manager = agent._runs()
        self.call = execution['call_id']
        self.key = execution['idempotency_key']
        self.args = execution['args']
        self.room = ctx.origin_chat_id
        self.adapter = getattr(agent, '_helene_continuity', None)
        if (self.adapter is None or self.adapter.desks is not desks or desks.tree.resolve() != agent.BASE.resolve()
                or not is_room(self.room) or self.room != ctx.delivery_chat_id):
            raise ValueError('unavailable')
        self.desk = desks.get(self.room)
        self.archive = rooms.archive_path(desks.tree, self.room)
        self.prior = None
        self.registration = ''
        self.admitted = False
        self._bound()

    def _bound(self):
        started = self.manager.outstanding_tools(self.ctx.run_id).get(self.call) or {}
        if (not self.call or self.key != f'telegram-outbox:{self.ctx.run_id}:tool:{self.call}'
                or started.get('tool') != 'reply' or started.get('args') != self.args
                or started.get('idempotency_key') != self.key or started.get('side_effect') is not True
                or started.get('idempotent') is not True):
            raise ValueError('unavailable')

    def _admit(self):
        from localharness import case_dispatch
        from work_delivery import admit_author
        if (self.agent._helene_continuity is not self.adapter or self.agent._runs() is not self.manager
                or not case_dispatch.returns_enabled(self.adapter, self.room)):
            raise ValueError('reply_paused')
        self._bound()
        admit_author(self.manager, self.ctx.run_id, ('running',))

    def _receipt(self, body, mid):
        import frame_language
        self.desk.sent.append(body)
        self.agent.addressed_replies.safe_accepted(self.desk.tree, self.ctx.run_id, self.room, mid,
                                                   delivery_key=self.key)
        return frame_language.text('work.reply.receipt', room=self.room, mid=mid)

    def recover(self):
        """Only a matching archive receipt can close the original intent. Never append."""
        import frame_language
        import work_origin
        rid = self.ctx.run_id
        entries = [e for e in self.manager.iter_events(rid, strict=True)
                   if e['kind'] == 'window_reply_intent' and e.get('call_id') == self.call]
        if not entries:
            return None
        entry, = entries
        proof = self.agent._run_result_json(rid, entry)
        wid = self.agent.work_hand.reply_id(self.ctx, self.args)
        if (entry.get('name') != 'window-work-reply' or proof['key'] != self.key or proof['room'] != self.room
                or proof['source'] != work_origin.source(self.ctx) or proof['work_id'] != wid):
            raise ValueError('reply_changed')
        self.prior = proof
        self.registration = frame_language.text('work.reply.original', wid=wid)
        with _path_lock(self.archive):
            if list(_report_generation(self.archive)) == proof['archive_before']:
                return None  # Known absent; even this replay must pass the guard and final check.
        text = proof['text']
        mid = self.desk.deliver_once(text, key=self.key, strict_archive=True, reconcile_only=True)
        return text, self._receipt(text, mid)

    def send(self, body):
        import work_origin
        check = self.agent.work_hand.check_reply
        self._admit()
        self.registration = check(self.agent.BASE, self.ctx, self.call, self.args, register=self.prior is None)

        def authorize():
            # Under the archive writer lock. An earlier interrupted write binds
            # both the exact guarded text and this generation through store_result.
            proof = dict(key=self.key, room=self.room, text=body, source=work_origin.source(self.ctx),
                         work_id=self.agent.work_hand.reply_id(self.ctx, self.args),
                         archive_before=list(_report_generation(self.archive)))
            self.manager.store_result(self.ctx.run_id, json.dumps(proof, ensure_ascii=False, sort_keys=True),
                                      call_id=self.call, name='window-work-reply', event_kind='window_reply_intent',
                                      media_type='application/json; charset=utf-8', idempotent=True)
            check(self.agent.BASE, self.ctx, self.call, self.args)
            self._admit()
            self.admitted = True

        mid = self.desk.deliver_once(body, key=self.key, strict_archive=True, authorize=authorize)
        return self._receipt(body, mid)


def install(agent_mod, desks: Desks) -> None:
    """Положить окно в `agent._TELETHON`. Вызывается один раз на старте раннера.

    Комнат окна много (задача A §3): адрес — ключ (`window`, `window-<hex>`)
    или имя комнаты; без адреса — комната текущего хода. Telegram-адреса здесь
    не наши: на них честный отказ особого типа.
    """

    hooks = agent_mod._TELETHON

    def _deliver(desk, text, *, label="", reply_evidence=False):
        scope = getattr(agent_mod, "_TOOL_EXECUTION", None)
        execution = scope.get() if scope is not None else None
        key = str((execution or {}).get("idempotency_key") or "")
        if key:
            message_id = desk.deliver_once(text, key=key)
            desk.sent.append(str(text))
            result = f"Отправлено → {label or desk.title} (окно Hélène, id {message_id})"
        else:
            result = desk.deliver(text, label=label)
            message_id, key = desk.last_delivery_id, desk.last_delivery_key
        observation = getattr(agent_mod, 'addressed_replies', None)
        current = agent_mod.run_context.current_run() if hasattr(agent_mod, 'run_context') else None
        if reply_evidence and observation is not None and current is not None:
            observation.safe_accepted(desks.tree, current.run_id, desk.stream, message_id, delivery_key=key)
        if reply_evidence:
            result = f"{result} [chat_id={desk.stream}]"
        return result

    def _refusal(target: str):
        # ⚠ Отказ СТРОКОЙ особого типа, а не исключением и не обычной квитанцией:
        # `DirectSendRefusal` — её способ отличить «не ушло» от «ушло», не нюхая текст.
        # Обычная строка здесь засчиталась бы как доставка, и её запись хода соврала бы.
        return agent_mod.DirectSendRefusal(
            f"не отправлено: наружу писать нечем — в этом продукте нет транспорта до "
            f"«{target}». Есть только комнаты окна: {desks.listing()}; чтобы сказать "
            f"это владельцу, отвечай обычной рукой ответа.")

    def _reply(chat_id, text, reply_to="") -> str:
        desk = desks.find(chat_id)
        if desk is None:
            return agent_mod.DirectSendRefusal(
                f"не отправлено: адрес «{chat_id}» — не комната окна. "
                f"Комнаты окна: {desks.listing()}.")
        return _deliver(desk, text, label=desks.speaker, reply_evidence=True)

    def _send_message(to, text) -> str:
        target = str(to or "").strip()
        if target in ("", desks.speaker):
            return _deliver(desks.current(agent_mod), text, label=desks.speaker)
        desk = desks.find(target)
        if desk is not None:
            return _deliver(desk, text, label=desks.speaker)
        return _refusal(target)

    def _send_file(path, caption="", to="", media_kind="document",
                   voice_note=False) -> str:
        src = Path(str(path))
        if not src.is_file():
            return f"Нет файла {path}."
        target = str(to or "").strip()
        desk = desks.current(agent_mod) if target in ("", desks.speaker) else desks.find(target)
        if desk is None:
            return _refusal(target)
        # Снимок выбранного рукой файла: в URL попадает только путь внутри
        # зарегистрированной папки артефактов, включая внешние исходники.
        from deskd import artifacts
        rel = artifacts.stage(desks.tree, src)
        kind = str(media_kind or "document")
        if voice_note or kind in ("audio", "voice"):
            kind = "audio"
        elif kind == "photo":
            kind = "image"
        note = str(caption or "").strip()
        if rel:
            scope = getattr(agent_mod, "_TOOL_EXECUTION", None)
            execution = scope.get() if scope is not None else None
            key = str((execution or {}).get("idempotency_key") or "")
            if key:
                message_id = desk.deliver_once(note, key=key, media_path=rel, media_kind=kind)
                desk.sent.append(note)
                return f"Отправлено → {desks.speaker} (окно Hélène, вложение {src.name}, id {message_id})"
            source_id = 'file-' + uuid.uuid4().hex
            desk.archive(note, outgoing=True, media_path=rel, media_kind=kind, source_id=source_id)
            desk.life(note or f"[вложение: {src.name}]", direction="out", actor=desk.agent_name,
                      source_id=source_id)
            desk.sent.append(note)
            return f"Отправлено → {desks.speaker} (окно Hélène, вложение {src.name})"
        return _deliver(desk, note, label=desks.speaker)

    def _fetch_context(chat_id, limit: int = 50) -> str:
        desk = desks.find(chat_id)
        if desk is None:
            return "(нет такого чата)"
        return "\n".join(desk.lines(int(limit)))

    def _read_chat(chat_ref, limit: int = 30) -> str:
        desk = desks.find(chat_ref)
        if desk is None:
            return f"(такого чата не найдено — комнаты окна: {desks.listing()})"
        return "\n".join(desk.lines(int(limit)))

    def _search_chats(query: str) -> str:
        needle = str(query or "").strip().lower()
        hits = [f"{desks.room_title(k)}: {k}" for k in desks.keys()
                if not needle or needle in desks.room_title(k).lower() or needle in k.lower()]
        if not hits:
            return f"(ничего не найдено — комнаты окна: {desks.listing()})"
        return "\n".join(hits)

    def _search_private_messages(query: str, limit: int = 20) -> str:
        needle = str(query or "").strip().lower()
        if not needle:
            return "Нужна непустая строка поиска."
        keys = desks.keys()
        hits = []
        for key in keys:
            title = desks.room_title(key)
            for line in desks.get(key).lines(2000):
                if needle in line.lower():
                    hits.append(f"[{title}] {line}" if len(keys) > 1 else line)
        if not hits:
            return "(ничего не найдено)"
        return "\n".join(hits[-max(1, int(limit)):])

    def _get_id(name_or_username: str):
        desk = desks.find(name_or_username)
        return desk.stream if desk is not None else None

    def _owner_read(chat_ref, limit=30):
        ctx = agent_mod._TURN_CHANNEL.get()
        if not getattr(ctx, 'owner_audience', False):
            raise ValueError('owner_window_required')
        target = desks.find(chat_ref)
        if target is None:
            raise ValueError('window_room_unavailable')
        return '\n'.join(target.lines(max(1, int(limit))))

    _honest_group_context(agent_mod, desks.tree)

    hooks["reply"] = _reply
    # Never let a missing local destination fall through to a network bridge.
    hooks['window_work_reply'] = lambda ctx, execution: _WindowWorkReply(agent_mod, desks, ctx, execution)
    hooks["send_message"] = _send_message
    hooks["send_file"] = _send_file
    hooks["fetch_context"] = _fetch_context
    hooks["read_chat"] = _read_chat
    hooks["read_other_chat"] = _owner_read
    hooks["search_chats"] = _search_chats
    hooks["search_private_messages"] = _search_private_messages
    hooks["get_id"] = _get_id
    hooks["find_telegram_id"] = _get_id
    hooks["resolve_entity"] = _get_id
    # Сенсор транспорта для сторожа тишины: локальное окно всегда «на связи», и
    # окна намеренного разрыва (как у Telegram при перелогине) здесь не бывает.
    hooks["transport_state"] = lambda: {"connected": True, "intentional_window": False}
    log.info("транспорт: окно вложено в её шов _TELETHON (%d крючка)", len(hooks))
