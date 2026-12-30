# -*- coding: utf-8 -*-
"""Telegram Bot API как ЕЁ транспорт — тот же шов, что окно и Telethon.

Зачем: MTProto-вход (номер, api_id/api_hash, сессия) отсекает большинство
тестеров продукта. Бот от BotFather — один токен в helene.json, и её организм
живёт в Telegram без выдачи ему человеческого аккаунта.

Устройство повторяет transport.py: наполняем `agent._TELETHON` крючками и НЕ
трогаем ни строчки её кода. Поверх desk-крючков встаёт маршрутизатор: комната
окна остаётся у окна, все остальные адреса — у бота.

Что здесь честно работает: приём (long-poll getUpdates в своём потоке),
отправка текстом и файлом, реакции, имя/описание бота (её update_profile),
чтение СВОИХ комнат из её же архивов. Чего у ботов нет — истории чужих чатов,
списка диалогов, первого слова незнакомцу, аватара, вступления по ссылке — то
отвечает честным отказом, а не изображает действие.

⚠ Восприятие пишет память ДО подтверждения курсора: сообщение сначала ложится
в архив и события жизни, потом offset уезжает в getUpdates. Упали между — при
рестарте Telegram отдаст сообщение снова, и dedupe_key его отсеет.

⚠ КТО ЗАПУСКАЕТ ХОД. Имя бота публично по построению, поэтому написать ему может
кто угодно, а ход агента — это деньги владельца и руки на его машине. Поэтому
входящее от постороннего ЗАПИСЫВАЕТСЯ в память (агент видит, что ему писали) и
НЕ запускает ход. Кому можно — `telegram.allow_from`: "owner" (по умолчанию),
"listed" (+ `telegram.allowed_ids`), "any" (прежнее поведение, теперь — явное
решение владельца).
"""
from __future__ import annotations

import json
import hashlib
import logging
import re
import mimetypes
import os
import sys
import threading

import boot
import telegram_proxy
import addressing
import telegram_media
import telegram_inputs
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from pathlib import Path

from transport import _append_jsonl, _registry, _write_json, is_room
from deskd import telegram_revisions as revisions

log = logging.getLogger("frame.botapi")


def bind_profile(tree, account):
    """Use the profile the transport actually confirmed, before recovery or catch-up."""
    from deskd import freeze
    # life_storage.start loads the selected core before starting either receiver.
    # A preserved pre-SQL tree has no forks_service module.
    service = sys.modules.get('forks_service')
    if service is not None:
        service.bind_account(str(account))
    freeze.bind(tree, account)


def _replace_archive(path: Path, rows) -> None:
    """Flush archive bytes before publishing its new file generation."""
    temporary = path.with_name('.telegram-' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8', newline='\n') as output:
            for row in rows:
                output.write(json.dumps(row, ensure_ascii=False) + '\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


_MSG_LIMIT = 4096          # потолок sendMessage; длиннее — режем по абзацам
_CAPTION_LIMIT = 1024
_POLL_TIMEOUT = 25         # long-poll: столько держит сервер, +10 наш сокет
_STALE_SEC = 90            # связь считается живой, пока последний poll моложе
_RECONNECT_WAKE_GRACE = 30  # свежие сообщения вокруг подключения ещё могут будить


# During an active session a short Telegram/proxy outage can span several
# long polls. Keep recent addressed messages eligible when the socket returns.
_RECENT_RECONNECT_SECONDS = 5 * 60


def _catchup_update(update: dict, wake_not_before: float) -> dict:
    """Retain missed history without turning old mentions into new conversations.

    The boundary belongs to the connection, not each batch: a slow backlog must
    not make messages sent after reconnection stale. Control commands are still
    handled by _ingest before this flag suppresses ordinary model admission.
    """
    message = update.get('message') or update.get('channel_post')
    if not isinstance(message, dict):
        return update
    try:
        created = float(message.get('date') or 0)
    except (ValueError, TypeError):
        return update
    if 0 < created < wake_not_before:
        return {**update, '_catchup': True}
    return update


# --------------------------------------------------------------------------- #
#  HTTP: stdlib, без зависимостей — продукт обязан подниматься на голой машине
# --------------------------------------------------------------------------- #

from deskd.telegram_http import Client as HttpClient, BotApiError


def _multipart(fields: dict[str, str], file_field: str, path: Path,
               mime: str) -> tuple[bytes, str]:
    boundary = "praxis" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; "
                       f'name="{name}"\r\n\r\n{value}\r\n').encode("utf-8"))
    chunks.append((f"--{boundary}\r\nContent-Disposition: form-data; "
                   f'name="{file_field}"; filename="{path.name}"\r\n'
                   f"Content-Type: {mime}\r\n\r\n").encode("utf-8"))
    chunks.append(path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), boundary


class BotClient(HttpClient):
    """Тонкий клиент Bot API. Ошибка метода — BotApiError, сеть — URLError."""

    def upload(self, method: str, file_field: str, path: Path, *,
               mime: str = "", timeout: float = 300.0, **params) -> dict | list:
        fields = {k: (json.dumps(v, ensure_ascii=False)
                      if isinstance(v, (dict, list, bool)) else str(v))
                  for k, v in params.items() if v is not None}
        mime = mime or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body, boundary = _multipart(fields, file_field, path, mime)
        req = urllib.request.Request(
            self._base + method, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return self._read(method, req, timeout)

    def download_file(self, file_id: str, destination: Path):
        if self._proxy_url:
            token=urllib.parse.urlsplit(self._base).path.removeprefix('/bot').strip('/')
            request=telegram_proxy.file_request(file_id,token,self._proxy_url,self._proxy_key)
            try:
                self._download(request,destination)
                self._proxy_media_status='ready'
                return
            except urllib.error.HTTPError as exc:
                if exc.code==404:
                    self._proxy_media_status='upgrade_required'
                    raise BotApiError('download',404,'Прокси Telegram нужно обновить: он ещё не передаёт вложения.') from None
                if exc.code==413: raise ValueError('Вложение больше 20 МБ — этот Telegram-канал не может его загрузить.') from None
                self._proxy_media_status='retry'
                raise
            except urllib.error.URLError:
                self._proxy_media_status='retry'
                raise
        info = self.call('getFile', file_id=file_id, _http_timeout=15)
        relative = str(info.get('file_path') or '')
        if not relative or relative.startswith('/') or '..' in relative.split('/'):
            raise ValueError('Telegram вернул неверный путь медиа.')
        url = self._base.replace('/bot', '/file/bot', 1).rstrip('/') + '/' + urllib.parse.quote(relative, safe='/')
        self._download(url,destination)

    def _download(self, url, destination):
        with self._open(url, timeout=30) as response:
            with Path(destination).open('wb') as target:
                total = 0
                while chunk := response.read(65536):
                    total += len(chunk)
                    if total > telegram_media.LIMIT: raise ValueError('Медиа больше доступного размера.')
                    target.write(chunk)

    def download_media(self, message: dict, destination: Path):
        selected = telegram_media.item(message)
        if not selected or not selected[1].get('file_id'): raise ValueError('Telegram не передал файл медиа.')
        self.download_file(selected[1]['file_id'],destination)


# --------------------------------------------------------------------------- #
#  Контакты: кого бот ВИДЕЛ. Единственный резолвер имён — Bot API не умеет
#  разыскивать произвольные @username, и врать об этом нельзя.
# --------------------------------------------------------------------------- #

class Contacts:
    def __init__(self, tree: Path):
        self._path = tree / "memory" / ".state" / "botapi_contacts.json"
        self._lock = threading.Lock()
        try:
            self._data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}
        if not isinstance(self._data, dict):
            self._data = {}

    def note(self, chat_id: str, *, name: str = "", username: str = "",
             kind: str = "user") -> None:
        with self._lock:
            row = self._data.get(str(chat_id)) or {}
            fresh = {"name": name or row.get("name") or "",
                     "username": (username or row.get("username") or "").lstrip("@"),
                     "kind": kind or row.get("kind") or "user",
                     "seen_at": time.time()}
            if {k: row.get(k) for k in ("name", "username", "kind")} != \
               {k: fresh[k] for k in ("name", "username", "kind")}:
                self._data[str(chat_id)] = fresh
                _write_json(self._path, self._data)
            else:
                self._data[str(chat_id)] = fresh

    def resolve(self, ref: str) -> str | None:
        needle = str(ref or "").strip()
        if not needle:
            return None
        if needle.lstrip("-").isdigit():
            return needle                     # числовому id верим как есть
        bare = needle.lstrip("@").lower()
        with self._lock:
            for cid, row in self._data.items():
                if (row.get("username") or "").lower() == bare:
                    return cid
            for cid, row in self._data.items():
                if bare in (row.get("name") or "").lower():
                    return cid
        return None

    def label(self, chat_id: str) -> str:
        row = self._data.get(str(chat_id)) or {}
        return row.get("name") or ("@" + row["username"] if row.get("username")
                                   else str(chat_id))

    def search(self, query: str, limit: int = 10) -> list[str]:
        needle = str(query or "").strip().lower()
        out = []
        with self._lock:
            for cid, row in sorted(self._data.items(),
                                   key=lambda kv: -float(kv[1].get("seen_at") or 0)):
                hay = " ".join((row.get("name") or "", row.get("username") or "")).lower()
                if not needle or needle in hay:
                    out.append(f"{self.label(cid)}: {cid}")
                if len(out) >= limit:
                    break
        return out


# --------------------------------------------------------------------------- #
#  КЕАТ: расписка захвата сообщения личного потока (1.0.0)
# --------------------------------------------------------------------------- #

def keat_capture(chat_id: str, line: str, *, actor: str, outgoing: bool,
                 source_id: str, is_dm: bool) -> dict | None:
    """Расписка захвата одного сообщения лички — или None (захвата нет/не положен).

    Решает политика дерева (`keat_live.capture_ingress`): поток должен быть записан в
    ней ровно один раз, а номер сообщения — точным числом Telegram. Всё остальное —
    None, и запись в память идёт как раньше. Полезная нагрузка — ТА ЖЕ строка, что
    ложится в память: проекция хода сверяет их байт в байт (`adopt_projection`).
    """
    if (os.environ.get("PRAXIS_KEAT_CAPTURE") != "on" or not is_dm
            or not str(source_id or "").isdecimal()):
        return None
    try:
        import keat_live
        return keat_live.capture_ingress(
            str(chat_id), is_dm=True, source_id=str(source_id),
            direction="out" if outgoing else "in",
            payload={"role": "assistant" if outgoing else "user",
                     "content": str(line), "actor": str(actor)})
    except Exception:
        log.debug("КЕАТ: расписка захвата не выдана [%s]", chat_id, exc_info=True)
        return None


# --------------------------------------------------------------------------- #
#  Комната бота: архив + события жизни, форматы её дерева
# --------------------------------------------------------------------------- #

class Rooms:
    """Записи и чтение переписки по чатам — в тех же файлах, что читают её кадр,
    group_context и окно: memory/groups/<id>.jsonl + реестр .state/group_context."""

    def __init__(self, tree: Path, memory_life, agent_name: str, *, owner_id=''):
        self.tree = Path(tree)
        self.owner_id = str(owner_id)
        self._life = memory_life
        self.agent_name = agent_name
        self._titles: dict[str, dict] = {}   # chat_id -> {title, is_dm, size}
        self._record_lock = threading.RLock()
        self.account = ""
        self.pending_inputs = None
        if hasattr(memory_life, 'botapi_archive_guard'):
            from localharness.group_tape import archive_guard
            memory_life.botapi_archive_guard = lambda account, wake: archive_guard(self, account, wake)

    def describe(self, chat_id: str, *, title: str, is_dm: bool,
                 size: int | None = None,
                 sender: tuple[str, str] | None = None) -> None:
        row = self._titles.setdefault(str(chat_id), {})
        row.update({"title": title, "is_dm": is_dm, "size": size})
        if sender is not None:
            row["last_sender"] = sender      # (имя, telegram id) — для owner-гейта

    def meta(self, chat_id: str) -> dict:
        known = self._titles.get(str(chat_id))
        if known:
            return known
        path = self.tree / "memory/.state/group_context" / (str(chat_id) + ".json")
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if saved.get("title"):
            return {"title": saved["title"], "is_dm": not str(chat_id).startswith("-")}
        # Карта комнат живёт в RAM и после рестарта пуста, а комнаты — на диске.
        # Минимум, который можно сказать честно по одному ключу: минусовый peer —
        # группа. Иначе ход из окна в группу после рестарта шёл бы личкой.
        return {"is_dm": not str(chat_id).startswith("-"), "title": ""}

    def _registry(self, chat_id: str, archive: Path) -> None:
        # Одна реализация реестра на оба транспорта (transport._registry): при
        # ошибке чтения архива прежние числа НЕ затираются нулём, а счёт идёт
        # приращением, а не полным перечитыванием файла на каждом сообщении.
        meta = self.meta(chat_id)
        _registry(self.tree, str(chat_id), archive,
                  participants=int(meta.get("size") or 2), title=str(meta.get("title") or ""))

    def record(self, chat_id: str, text: str, *, outgoing: bool, sender: str = "",
               source_id: str = "", ts: float | None = None,
               source: str = "botapi", edited: bool = False, historical: bool = False,
               media: dict | None = None, reply: dict | None = None, sender_id: str = "",
               capture=None, edit_ts=0) -> None:
        import datetime as dt
        moment = dt.datetime.fromtimestamp(ts, dt.timezone.utc) if ts else \
            dt.datetime.now(dt.timezone.utc)
        # Автор пишется и у ИСХОДЯЩИХ: имя агента правится в настройках, а без
        # подписи в строке вся прошлая переписка задним числом становилась
        # сказанной новым именем — и в окне, и в ленте, которую читает модель.
        row = {"timestamp": moment.isoformat(timespec="seconds"),
               "outgoing": bool(outgoing), "text": str(text),
               "sender_name": (self.agent_name if outgoing else (sender or "?")),
               'source_audience': {'chat': str(chat_id), 'is_dm': bool(self.meta(chat_id).get('is_dm', True)),
                                   'owner': bool(self.meta(chat_id).get('is_dm', True) and str(chat_id) == self.owner_id),
                                   'owner_id': self.owner_id}}
        if sender_id: row['sender_id']=sender_id
        if media: row.update(media)
        if reply and reply.get('message_id'):
            row['reply_to_message_id']=reply['message_id']
            row['reply_to_sender_name']=' '.join(str(x) for x in ((reply.get('from') or {}).get('first_name'),(reply.get('from') or {}).get('last_name')) if x)
            row['reply_to_text'] = str(reply.get('text') or reply.get('caption') or '')[:1000]
            for kind in ('photo', 'video', 'animation', 'sticker', 'voice', 'audio', 'document'):
                if reply.get(kind):
                    row['reply_to_media'] = kind
                    break
        if source_id:
            row["source_message_id"] = str(source_id)
            row["source"] = source
            if self.account:
                row["telegram_account"] = self.account
        archive = self.tree / "memory" / "groups" / (str(chat_id) + ".jsonl")
        with self._record_lock:
            state = None
            if source=="botapi" and source_id:
                state = revisions.status(self.tree,self.account,str(chat_id),source_id)
                if state and (state[0]<0 or (state[0]>0 and not edited)):
                    return
            if edited:
                row["edited"]=True
                if edit_ts: row["edit_ts"]=int(edit_ts)
            # Telegram message IDs identify the mirrored post, including edits
            # and catch-up. Legacy rows can be adopted only on an exact match.
            rows = []
            if source_id and archive.exists():
                rows = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()
                        if line.strip()]
            if row.get('reply_to_message_id') and not row.get('reply_to_text'):
                original = next((r for r in reversed(rows)
                    if str(r.get('source_message_id') or '') == str(row['reply_to_message_id'])
                    and r.get('telegram_account','') == row.get('telegram_account','')
                    and not r.get('deleted')), None)
                if original is not None:
                    row['reply_to_text'] = str(original.get('text') or '')[:1000]
                    row['reply_to_sender_name'] = original.get('sender_name') or row.get('reply_to_sender_name') or ''
                    if original.get('media_kind') or original.get('media'):
                        row['reply_to_media'] = original.get('media_kind') or original.get('media')
            existing = next((r for r in rows if str(r.get("source_message_id") or "") == str(source_id)
                             and r.get("source") == source
                             and r.get("telegram_account", "") == row.get("telegram_account", "")), None)
            if existing and (existing.get("deleted") or (existing.get("edited") and not edited)
                             or (existing.get("edit_ts") and int(edit_ts or 0)<int(existing["edit_ts"]))):
                return
            if existing is None and source_id:
                matches = [r for r in rows if not r.get("source_message_id") and
                           r.get('telegram_account', '') == row.get('telegram_account', '') and
                           all(r.get(k) == row[k] for k in ("timestamp", "outgoing", "text", "sender_name"))]
                existing = matches[0] if len(matches) == 1 else None
            if existing is not None:
                if media and media.get('media_source') and existing.get('media_source') != media['media_source']:
                    for key in list(existing):
                        if key.startswith('media_'): existing.pop(key,None)
                # Renaming must not relabel old authored messages.
                row["sender_name"] = existing.get("sender_name") or row["sender_name"]
                if all(existing.get(k) == v for k, v in row.items()):
                    if state and state[1]:
                        self.recover_revisions()
                    return
                existing.update(row)
                if edited:
                    existing["edited"] = True
                    existing["revision"] = int(existing.get("revision", 0)) + 1
                    row["revision"] = existing["revision"]
                    if source=="botapi" and source_id:
                        revisions.before(self.tree,self.account,str(chat_id),source_id,row["revision"])
                _replace_archive(archive, rows)
            else:
                if edited and source=="botapi" and source_id:
                    row["revision"]=1
                    revisions.before(self.tree,self.account,str(chat_id),source_id,1)
                elif (self._life is not None and source=="botapi" and self.account
                      and str(source_id).isdecimal()
                      and re.fullmatch(r"-?[1-9][0-9]*(?:__topic__[1-9][0-9]*)?",str(chat_id))):
                    revisions.before(self.tree,self.account,str(chat_id),source_id,0)
                    state = (0,1)
                published = capture(dict(row)) if capture is not None else None
                if historical and rows:
                    rows.append(row)
                    rows.sort(key=lambda r: (str(r.get("timestamp") or ""),
                                             int(r.get("source_message_id") or 0) if str(r.get("source_message_id") or '').lstrip('-').isdigit() else 0))
                    _replace_archive(archive, rows)
                else:
                    _append_jsonl(archive, row)
                if published is not None:
                    published()
            self._registry(chat_id, archive)
            if edited and source=="botapi" and source_id:
                self._project_edit(str(chat_id),row)
                return
            if state == (0,1):
                self._project_original(str(chat_id),row,pending=True)
                return
        self._project_original(str(chat_id),row,source=source,moment=moment)

    def _project_original(self,chat_id,row,*,pending=False,source=None,moment=None):
        if self._life is None:
            return
        import datetime as dt
        source_id = str(row.get("source_message_id") or "")
        source = row.get("source","botapi") if source is None else source
        outgoing = bool(row["outgoing"])
        sender = row.get("sender_name") or "?"
        text = row["text"]
        moment = moment or dt.datetime.fromisoformat(row["timestamp"])
        is_dm = bool(row["source_audience"]["is_dm"])
        # ⚠ Подпись — по правилу её живого раннера, и оно РАЗНОЕ для лички и группы.
        # В личке подпись снимается с обеих сторон: роль уже говорит, кто говорит, а
        # имя перед словами собеседника превращает его в пересказываемое третье лицо
        # (инцидент 03.08: она отвечала владельцу, говоря о нём в третьем лице). В группе
        # подпись ОСТАЁТСЯ на чужих репликах: говорящих много, и безымянная реплика
        # безадресна — первая же встреча двух агентов в теме 19 это показала: реплика
        # живого агента без подписи неотличима от реплики другого агента.
        line = str(text) if (outgoing or is_dm) else f"{sender or '?'}: {text}"
        actor = sender
        # КЕАТ (1.0.0): расписка захвата — ДО записи в память и ОБЕИМ сторонам лички
        # (его словам и её ответам). У неё в проде ответы не захватывались, и обслуженный
        # вызов нёс одну реплику вместо разговора; здесь лента захвачена целиком.
        occurrence = keat_capture(chat_id, line, actor=actor, outgoing=outgoing,
                                  source_id=source_id, is_dm=is_dm)
        try:
            self._life.record_message(
                str(chat_id), line,
                actor=actor,
                direction=("out" if outgoing else "in"), source=source,
                source_id=source_id or None,
                **({'telegram_account': row['telegram_account']} if row.get('telegram_account') else {}),
                is_dm=is_dm,
                ts=moment.timestamp(),
                dedupe_key=(f"{source}:{chat_id}:{source_id}:"
                            f"{'out' if outgoing else 'in'}"
                            + (':' + row['telegram_account'] if row.get('telegram_account') else '')
                            if source_id else ""),
                **({"keat_occurrence": occurrence} if occurrence else {}))
            if pending:
                revisions.complete(self.tree,self.account,chat_id,source_id,0)
        except Exception:
            log.exception("событие жизни не записалось [%s]", chat_id)

    def attach_media(self, chat_id: str, source_id: str, expected: dict, media: dict):
        if not re.fullmatch(r'-?\d+(?:__topic__\d+)?',chat_id): return False
        archive=self.tree/'memory/groups'/f'{chat_id}.jsonl'
        with self._record_lock:
            if not archive.is_file(): return False
            rows=[json.loads(line) for line in archive.read_text(encoding='utf-8').splitlines() if line.strip()]
            row=next((r for r in rows if str(r.get('source_message_id') or '')==source_id
                      and r.get('telegram_account', '') == self.account and not r.get('deleted')),None)
            if row is None or row.get('media_source')!=expected: return False
            published = (self.pending_inputs.media_update(chat_id, source_id, expected, media,
                                                         account=self.account)
                         if self.pending_inputs is not None else None)
            row.pop('media_error',None);row.update(media)
            _replace_archive(archive, rows)
            if published is not None:
                published()
        return True

    def archive_rows(self, chat_id: str, limit: int | None = 200) -> list[dict]:
        """Account-local tail for dialogue reconciliation, including tombstones."""
        from deskd import freeze
        chat_id = str(chat_id)
        archive = self.tree / "memory" / "groups" / (str(chat_id) + ".jsonl")
        # errors="replace": один битый байт архива (жёсткое убийство руннера
        # посреди записи, кончившийся диск) роняет ход UnicodeDecodeError —
        # подклассом ValueError, мимо `except OSError`, — и агент глохнет на
        # КАЖДОМ следующем сообщении, пока окно показывает чат целым.
        try:
            from .jsonl_tail import tail_lines
        except ImportError:
            from jsonl_tail import tail_lines
        def accepted(line):
            try:
                row = json.loads(line)
            except ValueError:
                return False
            if (not isinstance(row, dict) or row.get('system')
                    or row.get('telegram_account', '') != account):
                return False
            audience = row.get('source_audience') or {}
            if audience.get('owner_id') and audience['owner_id'] != self.owner_id:
                return False
            state = changes.get(str(row.get('source_message_id') or ''))
            return (row.get('deleted') or not state or state == (0, 1)
                    or state == (row.get('revision', 0), 0) and state[0] >= 0)
        with self._record_lock:
            account = self.account
            if account and freeze.blocked(self.tree, chat_id, account=account):
                return []
            changes = revisions.peer_status(self.tree, account, chat_id)
            return [json.loads(line) for line in tail_lines(archive, limit, accept=accepted)]

    def lines(self, chat_id: str, limit: int = 200) -> list[str]:
        out = []
        for row in self.archive_rows(chat_id, limit):
            if row.get('deleted'):
                continue
            text = str(row.get("text") or "").strip()
            if not text:
                continue
            who = str(row.get("sender_name") or "").strip() or (
                self.agent_name if row.get("outgoing") else "?")
            out.append(f"{who}: {text}")
        return out

    def quote_allowed(self, room: str, mid: str) -> bool:
        """Old messages are addressable. A known deletion or foreign thread wins."""
        peer, _ = peer_thread(room)
        if not re.fullmatch(r"-?[1-9][0-9]*", peer):
            return False
        with self._record_lock:
            state = revisions.status(self.tree, self.account, room, mid)
            if state and state[0] < 0:
                return False
            if not peer.startswith("-"):
                return True
            # Archives are partitioned by thread. Never treat two groups with
            # equal message numbers, or two different accounts, as one source.
            for path in (self.tree / "memory/groups").glob(peer + "*.jsonl"):
                if path.stem == room or peer_thread(path.stem)[0] != peer:
                    continue
                with path.open(encoding="utf-8") as archive:
                    for line in archive:
                        if mid not in line:
                            continue
                        row = json.loads(line)
                        if (row.get("source") == "botapi"
                                and row.get("telegram_account", "") == self.account
                                and str(row.get("source_message_id")) == mid):
                            return False
        return True

    def delete(self, peer: str, message_ids: list[int]) -> None:
        ids = {str(mid) for mid in message_ids}
        with self._record_lock:
            files = list((self.tree / "memory" / "groups").glob("*.jsonl"))
            def match(row):
                return (row.get("source") == "botapi" and row.get("telegram_account", "") == self.account
                        and str(row.get("source_message_id") or "") in ids)
            if not peer:
                peers = {peer_thread(p.stem)[0] for p in files if not p.stem.startswith('-')
                         for line in p.read_text(encoding="utf-8").splitlines() if line.strip() and match(json.loads(line))}
                if len(peers) != 1:
                    return
                peer = peers.pop()
            if not re.fullmatch(r"-?[1-9][0-9]*",str(peer)):
                return
            for mid in ids:
                if mid.isdecimal():
                    revisions.before(self.tree,self.account,str(peer),mid,-1)
            for path in files:
                base = peer_thread(path.stem)[0]
                if (peer and base != peer) or (not peer and base.startswith('-')):
                    continue
                rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
                changed = False
                for row in rows:
                    if match(row) and not row.get('deleted'):
                        row['deleted'] = True
                        changed = True
                if changed:
                    _replace_archive(path, rows)
                    self._registry(path.stem, path)
                if self._life is not None:
                    for row in rows:
                        if match(row) and row.get("deleted"):
                            native = row["source_message_id"]
                            self._life.record_message(path.stem, "[deleted]", source="botapi", actor="Telegram",
                                    direction="in", source_id=f"{native}:delete", telegram_account=self.account,
                                    dedupe_key=f"botapi:{path.stem}:{native}:in:{self.account}:delete")

            for mid in ids:
                revisions.complete(self.tree,self.account,str(peer),mid,-1)

    def _project_edit(self,chat_id,row):
        import datetime as dt
        if self._life is None:
            return
        native=str(row["source_message_id"])
        rev=int(row["revision"])
        out=bool(row.get("outgoing"))
        dm=bool((row.get("source_audience") or {}).get("is_dm",True))
        sender=row.get("sender_name") or "?"
        text=str(row.get("text") or "")
        line=text if out or dm else f"{sender}: {text}"
        direction="out" if out else "in"
        key=f"botapi:{chat_id}:{native}:{direction}"
        if self.account: key+=":"+self.account
        key+=f":{rev}:"+hashlib.sha256(text.encode()).hexdigest()
        self._life.record_message(chat_id,line,source="botapi",actor=sender,direction=direction,
                source_id=f"{native}:edit:{rev}",is_dm=dm,revision_order=rev,telegram_account=self.account,
                dedupe_key=key,ts=dt.datetime.fromisoformat(row["timestamp"]).timestamp())
        revisions.complete(self.tree,self.account,chat_id,native,rev)

    def recover_revisions(self):
        with self._record_lock:
            for room,native,rev in revisions.pending(self.tree,self.account):
                if not re.fullmatch(r"-?[1-9][0-9]*(?:__topic__[1-9][0-9]*)?",room) or not native.isdecimal():
                    raise ValueError("Invalid pending Telegram revision")
                if rev<0:
                    self.delete(room,[int(native)])
                    continue
                archive=self.tree/"memory/groups"/(room+".jsonl")
                if not archive.is_file():
                    continue
                with archive.open(encoding="utf-8") as rows:
                    for line in rows:
                        row=json.loads(line)
                        if (row.get("source")=="botapi" and str(row.get("source_message_id"))==native
                                and row.get("telegram_account","")==self.account and row.get("revision",0)==rev
                                and not row.get("deleted")):
                            if rev == 0:
                                self._project_original(room,row,pending=True)
                            else:
                                self._project_edit(room,row)
                            break

    def dm_archives(self) -> list[str]:
        """Чаты-лички бота (для поиска по личкам): положительный id = человек."""
        root = self.tree / "memory" / "groups"
        if not root.is_dir():
            return []
        return [p.stem for p in root.glob("*.jsonl")
                if p.stem.lstrip("-").isdigit() and not p.stem.startswith("-")]


# --------------------------------------------------------------------------- #
#  Сам транспорт
# --------------------------------------------------------------------------- #

def _placeholder(message: dict) -> str:
    """Медиа без STT/глаз в v1 — честный плейсхолдер с тем, что знаем."""
    caption = str(message.get("caption") or "").strip()
    if "photo" in message:
        base = "[фото]"
    elif "voice" in message:
        base = (f"[голосовое, {int((message['voice'] or {}).get('duration') or 0)} с "
                "— расшифровки в этой версии нет]")
    elif "video_note" in message:
        base = "[кружок — просмотра в этой версии нет]"
    elif "audio" in message:
        base = f"[аудио: {(message['audio'] or {}).get('file_name') or ''}]".replace(": ]", "]")
    elif "document" in message:
        base = f"[файл: {(message['document'] or {}).get('file_name') or 'без имени'}]"
    elif "sticker" in message:
        base = f"[стикер {(message['sticker'] or {}).get('emoji') or ''}]".replace(" ]", "]")
    elif "video" in message:
        base = "[видео]"
    elif "animation" in message:
        base = "[анимация]"
    elif "location" in message:
        loc = message["location"] or {}
        base = f"[локация {loc.get('latitude')}, {loc.get('longitude')}]"
    else:
        return caption
    return (base + ("\n" + caption if caption else "")).strip()


def _chunks(text: str, limit: int = _MSG_LIMIT) -> list[str]:
    """Direct replies: preserve all separators and count astral characters twice."""
    body = str(text or "")
    if len(body.encode('utf-16-le')) <= 2 * limit:
        return [body]
    try:
        from telegram_text import split_text
    except ModuleNotFoundError as exc:
        if exc.name != 'telegram_text':
            raise
        # A retained pre-splitter core or standalone transport lacks the
        # Markdown-aware planner. Still preserve bytes and UTF-16 bounds.
        parts, start, used = [], 0, 0
        for index, char in enumerate(body):
            width = 2 if ord(char) > 0xffff else 1
            if width > limit:
                raise ValueError('one character exceeds the Telegram text limit')
            if used + width > limit:
                parts.append(body[start:index])
                start, used = index, 0
            used += width
        return [*parts, body[start:]]
    return list(split_text(body, limit))


def peer_thread(conversation_id: str) -> tuple[str, int | None]:
    """Ключ разговора -> (peer_id, тема|None).

    Конвенция ЖИВОГО дерева, дословно: место = настоящая тема форума, ключ
    `<chat>__topic__<id>` (см. telegram_routes; читатели окна режут по нему же).
    Обычный чат — ключ без суффикса.
    """
    peer, _, thread = str(conversation_id).partition("__topic__")
    return peer, (int(thread) if thread.isdigit() else None)


def is_telegram_key(ref: str) -> bool:
    """Похож ли адрес на телеграмный ключ (id чата, с темой или без)."""
    return peer_thread(ref)[0].lstrip("-").isdigit()


class _QuoteRejected(ValueError):
    pass


class BotTransport:
    @staticmethod
    def media_identity(tg):
        fields = ['owner_id', 'mode', 'bot_token', 'api_id', 'api_hash']
        return hashlib.sha256(json.dumps([str(tg.get(k) or '').strip() for k in fields]).encode()).hexdigest()

    def __init__(self, agent_mod, tree: Path, memory_life, cfg: dict):
        tg = dict(cfg.get("telegram") or {})
        self.media_account = self.media_identity(tg)
        self.agent = agent_mod
        self._cfg = cfg
        self.tree = Path(tree)
        self.client = BotClient.from_config(cfg)
        # Пульс хода (turn_pulse): последний входящий id по комнате — чтобы правка
        # поста «думаю» не перебивала человека, написавшего следом; крючок перед
        # первой отправкой наружу — снять пост до ответа.
        self.last_incoming: dict[str, int] = {}
        self.before_send = None
        # 25.09 (G): крючок приёма — раннер кладёт входящее в накопитель уведомлений
        # (core/notices) ДО хода: пока идёт ход в другом чате, это единственный путь
        # узнать о сообщении в следующем вводе модели. Зовётся из потока приёма.
        self.on_incoming = None
        self.owner_control = None
        self.autonomy_control = None
        self._cooldown_init_lock = threading.RLock()
        # .strip(): id сверяется СТРОКОЙ (`ident == str(self.owner_id)`), и
        # " 111 " из руками правленного helene.json не совпал бы с "111"
        # никогда — владелец получил бы бота, молчащего лично на него.
        self.owner_id = str(tg.get("owner_id") or "").strip()
        # Кому позволено ЗАПУСКАТЬ ход на деньги и на машине владельца.
        # По умолчанию — только владельцу: имя бота публично по построению, и до
        # этой правки любой посторонний, написавший боту, получал полный ход
        # агента (93 руки из 95, включая shell, fs_write, git, restart_self).
        self.allow_from = str(tg.get("allow_from") or "owner").strip().lower()
        if self.allow_from not in ("owner", "listed", "any"):
            log.warning("telegram.allow_from = %r — не знаю такого; беру owner",
                        self.allow_from)
            self.allow_from = "owner"
        self.allowed_ids = {str(x).strip() for x in (tg.get("allowed_ids") or [])
                            if str(x).strip()}
        self._stuck: dict = {}      # апдейт, который не переваривается: {id, n}
        self._muted: set[str] = set()   # о ком уже сказано «не отвечаю» — в лог один раз
        owner_name = str((cfg.get("owner") or {}).get("name") or "владелец")
        self.owner_name = owner_name
        agent_name = boot.agent_name(cfg)
        self.rooms = Rooms(tree, memory_life, agent_name, owner_id=self.owner_id)
        self.contacts = Contacts(tree)
        self.me: dict = {}
        self.username = ""
        self._offset_path = tree / "memory" / ".state" / "botapi_offset.json"
        self._topic_names: dict[tuple[str, int], str] = {}   # (chat, тема) -> имя
        self._pending: deque[str] = deque()
        self._pending_set: set[str] = set()
        self._queue_lock = threading.Lock()
        self._last_poll_ok = 0.0
        self._last_profile_ok = 0.0
        self._ready = False
        self._connection_state = "connecting"
        self._thread = None
        self._start_lock = threading.Lock()
        self._wake_senders: dict[str, tuple[str, str]] = {}
        # 07.10 (агент): приоритетная реплика чата — следующий ход этого чата
        # открывается баннером «ПРИОРИТЕТ». Ключ чата: пока ход не начался;
        # handle_bot снимает флаг себе в locals ДО чтения очереди сообщений.
        self._wake_priority: dict[str, bool] = {}
        # 07.10: гист приоритетной реплики — для баннера фокус-окна. История
        # хода несёт строки «Имя: текст», парсить её задним числом ненадёжно;
        # гист фиксируется в момент приёма, вместе с флагом.
        self._wake_priority_gist: dict[str, str] = {}
        self._wake_priority_rows: dict[str, list[dict]] = {}
        self._stop = threading.Event()
        self.sent_now: list[tuple[str, str]] = []   # (chat_id, text) этого хода
        # A profile-less constructor may only load receipts, not replay them.
        self.inputs = telegram_inputs.PendingInputs(tree, rooms=self.rooms)
        self.rooms.pending_inputs = self.inputs
        if not self.owner_id and self.allow_from != "any":
            log.warning("telegram.owner_id не задан: владельца в Telegram нет, и ход "
                        "по входящему не пойдёт ни от кого. Впиши свой id в "
                        "настройках (или telegram.allow_from=\"any\", если бот "
                        "заведомо открыт всем).")

    # ------------------------------------------------------------- жизнь
    def start(self) -> None:
        # getMe belongs to the receiving thread too: an offline first launch
        # must keep the window responsive and recover without a manual restart.
        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._stop.is_set():
                return
            self._thread = threading.Thread(target=self._poll_forever,
                                            name="telegram-poll", daemon=True)
            self._thread.start()

    def refresh_identity(self) -> None:
        profile = self.client.call("getMe")
        if not isinstance(profile, dict) or not profile.get("id"):
            raise RuntimeError("Telegram did not confirm its own profile")
        with self.rooms._record_lock:
            bind_profile(self.tree, profile['id'])
            self.me = dict(profile)
            self.rooms.account = str(profile["id"])
            self.inputs.recover_archive(self.rooms)
            self.rooms.recover_revisions()
        self.username = str(profile.get("username") or "")
        self._last_profile_ok = time.monotonic()

    def _connect(self) -> None:
        self.refresh_identity()
        self._ready = True
        log.info("Telegram %s: @%s (id %s) — приём запущен", self.transport_kind,
                 self.username, self.me.get("id"))

    @property
    def transport_kind(self) -> str:
        return "Bot API" + (" через сервер" if getattr(self.client, "_proxy_url", "") else "")

    def set_agent_name(self, name: str) -> None:
        self._cfg = {**self._cfg, "agent": {"name": str(name)}}
        self.rooms.agent_name = str(name)

    def proxy_line(self) -> str:
        url=str(getattr(self.client,'_proxy_url','') or '')
        if not url:
            route=getattr(self.client,'route',None)
            mode=getattr(route,'mode','system')
            return 'Telegram: '+{'system':'системные настройки сети приложения.',
                'direct':'прямое соединение без прокси.',
                'proxy':'выбранный HTTP/HTTPS-прокси приложения; тот же маршрут у проверки бота и кнопки Mini App.'}.get(mode,'маршрут приложения.')
        status=getattr(self.client,'_proxy_media_status','unknown')
        media={'upgrade_required':'Прокси ещё не умеет передавать файлы: требуется обновление шлюза на сервере.',
               'ready':'Загрузка файлов через этот прокси проверена.',
               'retry':'Загрузка файлов через прокси временно не прошла; ожидает повтора.'}.get(status,'Файловая часть прокси ещё не проверена в этом запуске.')
        if self.transport_kind.startswith('MTProto'): media='Медиа и сообщения идут тем же MTProto-соединением через WSS.'
        return (f'Telegram: серверный прокси {telegram_proxy.public_address(url)}. {media} '
                'Настройка принадлежит этому агенту: блок telegram.proxy в helene.json, карточка Telegram → Telegram через сервер. '
                'Сессия Telegram, архив и решения о пробуждении остаются на этом компьютере. Ключ прокси — секрет; в сообщения его не выводить.')

    def is_named(self, text: str) -> bool:
        profile = getattr(self, "me", None) or {}
        cfg = getattr(self, "_cfg", {})
        names = [boot.agent_name(cfg)] if cfg else []
        display = " ".join(str(profile.get(k) or "").strip()
                           for k in ("first_name", "last_name")).strip()
        names.extend([display, str(profile.get("first_name") or "").strip()])
        username = str(profile.get("username") or getattr(self, "username", "")).strip().lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]+", username):
            names.append("@" + username)
            if re.search(r"(?<![\w@])/[A-Za-z0-9_]+@" + re.escape(username)
                         + r"(?![\w@])", str(text or ""), re.IGNORECASE):
                return True
        strict = any(re.search(r"(?<![\w@])" + re.escape(name) + r"(?![\w@])",
                               str(text or ""), re.IGNORECASE)
                     for name in set(names) if name)
        if strict:
            return True
        # 07.10 (агент): имя «не в чистом виде» — рычаг PRAXIS_WAKE_ON_NAME.
        # loose: «агента»/«агентом» будят (строгий матчинг их пропускал —
        # в общем чате агент молчал, пока владелец не реплайнул). off = прежнее.
        if addressing.wake_on_name() == "loose":
            return addressing.name_matches_loose(text, [n for n in names if n])
        return False

    def wake_sender(self, chat_id: str) -> tuple[str, str]:
        with self._queue_lock:
            return self._wake_senders.get(str(chat_id)) or ("кто-то", "")

    def stop(self) -> None:
        self._stop.set()

    def connected(self) -> bool:
        stop = getattr(self, "_stop", None)
        last_ok = getattr(self, "_last_poll_ok", 0)
        return (not (stop is not None and stop.is_set()) and last_ok > 0
                and (time.time() - last_ok) < _STALE_SEC)

    def status_line(self) -> str:
        state = "приём работает" if self.connected() else {
            "connecting": "подключается; приём ещё не подтверждён",
            "retrying": "связь потеряна; подключение повторяется автоматически",
            "unauthorized": "авторизация не подтверждена; проверь настройки Telegram",
            "conflict": "приём занят другим подключением с тем же токеном",
            "syncing": "связь восстановлена; обновляется история сообщений",
        }.get(getattr(self, "_connection_state", "connecting"), "приём не подтверждён")
        if getattr(self, "_stop", None) is not None and self._stop.is_set():
            state = "остановлен"
        return f"Telegram: {self.transport_kind}; {state}. Ответ модели не подтверждает доставку Telegram."

    def identity_line(self) -> str:
        """Own Telegram identity from getMe, without changing authored identity."""
        profile = getattr(self, "me", None)
        if not isinstance(profile, dict):
            return ""
        username = str(profile.get("username") or "").strip().lstrip("@")
        ident = str(profile.get("id") or "")
        parts = []
        display = " ".join(str(profile.get(k) or "").strip()
                           for k in ("first_name", "last_name")).strip()
        if display:
            parts.append("имя " + json.dumps(display, ensure_ascii=False))
        if re.fullmatch(r"[A-Za-z0-9_]+", username):
            parts.append(f"ник @{username}")
        if ident.isascii() and ident.isdecimal() and int(ident) > 0:
            parts.append(f"ID {ident}")
        return ("Твой Telegram-аккаунт (подтверждён транспортом): "
                + "; ".join(parts) + ".") if parts else ""

    def has_pending_turn(self) -> bool:
        with self._queue_lock:
            return bool(self._pending)

    def pop_pending(self) -> str | None:
        with self._queue_lock:
            if not self._pending:
                return None
            chat_id = self._pending.popleft()
            self._pending_set.discard(chat_id)
            getattr(self, '_arrival', {}).pop(chat_id, None)
            return chat_id

    def night_candidate(self, considered):
        """Peek only. No model work, I/O or changes of rank under the lock."""
        with self._queue_lock:
            return next(((k, t) for k, t in getattr(self, '_arrival', {}).items()
                         if (k, t) not in considered), None)

    def take_slice(self, *, night=None, nomination=None):
        """Reserve one DM, one priority head and the oldest room, without repeats.

        The lock only covers selection. New arrivals during an expensive turn
        wait until the next pass, even if they promote the same urgent room.
        The durable pending-input gate still decides at actual admission.
        """
        with self._queue_lock:
            if not self._pending:
                return ()
            arrival = getattr(self, '_arrival', {})
            owner = str(self.owner_id)
            if night is None:
                selected = [owner] if owner in self._pending_set else []
                selected.extend([self._pending[0], next(iter(arrival), self._pending[0])])
            elif night == 'ask' and nomination is not None:
                key, since = nomination
                selected = [key] if key in arrival and arrival[key] == since else []
            elif night in ('owner', 'dm', 'addressed'):
                # One loan only. Priority promotions change deque order but
                # not arrival order; a fresh urgent wake cannot overtake the
                # oldest eligible room at every completed stage.
                candidate = next((key for key in arrival
                                  if night == 'addressed' or (night == 'dm' and key.isdecimal())
                                  or key == owner), None)
                selected = [candidate] if candidate is not None else []
            else:
                return ()
            result = []
            for key in dict.fromkeys(selected):
                self._pending.remove(key)
                self._pending_set.remove(key)
                result.append((key, arrival.pop(key, None)))
            return result

    def take_priorities(self, chat_id: str) -> list[dict]:
        with self._queue_lock:
            self._wake_priority.pop(str(chat_id), None)
            self._wake_priority_gist.pop(str(chat_id), None)
            return self._wake_priority_rows.pop(str(chat_id), [])

    def restore_priorities(self, chat_id: str, rows: list[dict]) -> None:
        if not rows:
            return
        with self._queue_lock:
            pending = self._wake_priority_rows.setdefault(str(chat_id), [])
            seen = {row['id'] for row in pending}
            pending[:0] = [row for row in rows if row['id'] not in seen]

    def _enqueue(self, chat_id: str, *, urgent: bool = False) -> None:
        with self._queue_lock:
            if urgent and chat_id in self._pending_set:
                self._pending.remove(chat_id)
                self._pending.appendleft(chat_id)
                return
            if chat_id not in self._pending_set:
                self._pending_set.add(chat_id)
                if not hasattr(self, '_arrival'):
                    self._arrival = {}
                self._arrival[chat_id] = time.monotonic()
                (self._pending.appendleft if urgent else self._pending.append)(chat_id)
            else:
                return
        wake = getattr(self, "_wake_consumer", None)
        if wake is not None:
            wake()

    # ------------------------------------------------------------- приём
    def _load_offset(self) -> int:
        try:
            saved = json.loads(self._offset_path.read_text(encoding='utf-8'))
            if saved.get('account') and saved['account'] != self.rooms.account:
                return 0
            return int(saved.get('offset') or 0)
        except (OSError, ValueError):
            return 0

    def _save_offset(self, offset: int) -> None:
        _write_json(self._offset_path, {'offset': int(offset), 'account': self.rooms.account})

    def _record_connection(self, state, *, error='', retry_after=0):
        from deskd.telegram_http import connection_identity
        from localharness.package_notice import write
        try:
            import psutil
            now=time.time()
            write(self.tree/'memory/.state/telegram-connection.json',{
                'identity':connection_identity(self._cfg),'pid':os.getpid(),'state':state,
                'process_started':psutil.Process().create_time(),
                'at':now,'last_attempt':getattr(self,'_last_attempt',now),
                'last_success':getattr(self,'_last_poll_ok',0),'error':error,
                'retry_at':now+retry_after if retry_after else 0})
        except Exception:
            log.debug('Telegram connection status could not be saved',exc_info=True)

    def _wait_connection_retry(self, seconds):
        deadline=time.monotonic()+seconds
        while not self._stop.is_set():
            try:
                revision=(self.tree/'memory/.state/telegram-retry.json').stat().st_mtime_ns
                if revision!=getattr(self,'_retry_revision',0):
                    self._retry_revision=revision
                    return
            except OSError: pass
            remaining=deadline-time.monotonic()
            if remaining<=0 or self._stop.wait(min(remaining,1)):return

    def _thaw_snapshot(self, account):
        from deskd import freeze
        return freeze.pending(getattr(self, "tree", None), account)

    def _poll_forever(self) -> None:
        offset_account = None
        wake_not_before = int(time.time()) - _RECONNECT_WAKE_GRACE
        connected_once = self._ready
        while not self._stop.is_set():
            try:
                self._last_attempt=time.time()
                request_method = 'getMe'
                if not self._ready:
                    self._record_connection('connecting')
                    self._connect()
                    grace = _RECENT_RECONNECT_SECONDS if connected_once else _RECONNECT_WAKE_GRACE
                    wake_not_before = max(wake_not_before, int(time.time()) - grace)
                    connected_once = True
                elif time.monotonic() - self._last_profile_ok >= 60:
                    self.refresh_identity()
                request_method = 'getUpdates'
                account = str((getattr(self, "me", None) or {}).get("id") or "")
                if account != offset_account:
                    offset = self._load_offset()
                    offset_account = account
                thaw = self._thaw_snapshot(account)
                updates = self.client.call(
                    "getUpdates", _http_timeout=_POLL_TIMEOUT + 10,
                    offset=offset or None, timeout=0 if thaw else _POLL_TIMEOUT,
                    allowed_updates=["message", "edited_message", "channel_post", "edited_channel_post"])
                if thaw and updates == []:
                    # No negative offset and no queue jump. Other rooms must be
                    # durably ingested even while a thawed room drains.
                    from deskd import freeze
                    freeze.finish(self.tree, account, thaw)
            except BotApiError as exc:
                self._last_poll_ok = 0.0
                self._ready = False
                self._connection_state = "unauthorized" if exc.code in (401, 403) else "retrying"
                if exc.code == 409:
                    # Второй поллер этого же токена. Молча делить апдейты нельзя:
                    # половина сообщений уезжала бы в чужой процесс.
                    log.error("getUpdates 409: этот токен уже поллит кто-то ещё — "
                              "жду 30 с (%s)", exc.description)
                    self._connection_state = "conflict"
                    self._record_connection('error',error='Этот бот уже принимает сообщения в другой запущенной копии (409).',retry_after=30)
                    self._wait_connection_retry(30)
                    continue
                log.warning("getUpdates упал: %s — пауза %d c", exc,
                            max(3, int(exc.retry_after or 3)))
                self._record_connection('error',error=f'Telegram отказал в подключении (HTTP {exc.code}).',retry_after=max(3,exc.retry_after or 3))
                self._wait_connection_retry(max(3, exc.retry_after or 3))
                continue
            except Exception as exc:
                self._last_poll_ok = 0.0
                self._ready = False
                self._connection_state = "retrying"
                # Exception strings may contain credential-bearing request URLs.
                cause = getattr(exc, 'reason', exc)
                errno = getattr(cause, 'winerror', None) or getattr(cause, 'errno', None)
                log.warning("Telegram %s: %s (%s, errno=%s) — повтор через 5 с",
                            request_method, type(exc).__name__, type(cause).__name__,
                            errno if isinstance(errno,int) else '-')
                self._record_connection('error',error='Не удалось подключиться к Telegram: '+type(exc).__name__,retry_after=5)
                self._wait_connection_retry(5)
                continue
            self._last_poll_ok = time.time()
            self._connection_state = "connected"
            self._record_connection('ready')
            stalled = False
            for update in updates or []:
                update_id = int(update.get("update_id") or 0)
                try:
                    self._ingest(_catchup_update(update, wake_not_before))
                except Exception:
                    # ⚠ Курсор двигался ЗДЕСЬ ЖЕ, на упавшем апдейте, и
                    # подтверждённый offset — необратимое удаление сообщения на
                    # стороне Telegram: слово владельца исчезало навсегда, вопреки
                    # обещанию шапки этого файла («упали между — Telegram отдаст
                    # сообщение снова»). Теперь курсор стоит на непереваренном
                    # апдейте и Telegram отдаёт его снова (dedupe_key отсеет
                    # повтор). Пока запись не подтверждена, курсор остаётся
                    # на сообщении; пауза растёт до 30 секунд.
                    if self._stuck.get("id") == update_id:
                        self._stuck["n"] = int(self._stuck.get("n") or 0) + 1
                    else:
                        self._stuck = {"id": update_id, "n": 1}
                    log.exception("апдейт %s не записался (попытка %d) — курсор "
                                  "оставляю на нём", update_id, self._stuck["n"])
                    stalled = True
                    break
                else:
                    if self._stuck.get("id") == update_id:
                        self._stuck = {}
                offset = max(offset, update_id + 1)
            if updates:
                # Восприятие уже в памяти — теперь можно подтвердить курсор.
                self._save_offset(offset)
            if stalled:
                self._stop.wait(min(30, 2 * int(self._stuck.get("n") or 1)))
            if not self._stop.is_set():
                try: telegram_media.recover(self.tree,self.client,self.rooms)
                except Exception: log.warning('Вложения Telegram ждут повторной загрузки.')

    def _capture_allowed(self, update, message, *, outgoing, edited, is_dm, sender_id):
        """The same ordinary wake gates, evaluated before archive publication."""
        if outgoing or edited or update.get("_history") or update.get("_catchup"):
            return False
        import owner_stop
        if owner_stop.paused() or not re.fullmatch(r"[1-9]\d*", str(sender_id)):
            return False
        word = str(message.get("text") or "").strip()
        if re.fullmatch(r"/(pause|resume)(?:@[A-Za-z0-9_]+)?", word, re.I):
            return False
        if re.fullmatch(r'/(app|start)(?:@[A-Za-z0-9_]+)?(?:\s+helene)?', word, re.I):
            return False
        command = word.split(maxsplit=1)
        panic = re.fullmatch(r"/panic(?:@([A-Za-z0-9_]+))?", command[0], re.I) if command else None
        if panic and (not panic[1] or panic[1].lower() == str(self.username).lower()):
            return False
        return (is_dm or self._addressed(message)) and self.is_allowed(sender_id)

    def _ingest(self, update: dict) -> None:
        if update.get('_deleted'):
            self.rooms.delete(str(update.get('_peer') or ''), update['_deleted'])
            return
        message = (update.get("message") or update.get("edited_message")
                   or update.get("channel_post") or update.get("edited_channel_post"))
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = str(chat.get("id") or "")
        if not chat_id:
            return
        self_id = str((getattr(self, "me", None) or {}).get("id") or "")
        outgoing = bool(update.get("_outgoing"))
        if self_id and str(sender.get("id") or "") == self_id:
            if not outgoing:
                return                  # bot echoes; MTProto marks true own posts
        # Другие боты — тоже участники разговора. Их сообщения попадают в
        # память до гейтов адресации и допуска, как сообщения людей; эти
        # гейты ниже решают только, запускать ли ход.
        is_dm = str(chat.get("type") or "") == "private"
        sender_name = " ".join(x for x in (sender.get("first_name"),
                                           sender.get("last_name")) if x).strip() \
            or (sender.get("username") or "кто-то")
        title = str(chat.get("title") or sender_name)
        # Место = настоящая тема форума, не адрес реплая (закон её механики мест).
        # Каждая тема — свой разговор: свой архив, свой кадр, своя эпоха.
        thread_id = (int(message.get("message_thread_id") or 0)
                     if message.get("is_topic_message") else None)
        conversation = f"{chat_id}__topic__{thread_id}" if thread_id else chat_id
        from deskd import freeze
        if freeze.blocked(getattr(self,'tree',None),conversation, when=message.get('date') or 0,
                          mid=message.get('message_id'), account=self_id):
            cmd = str(message.get('text') or '').strip().split(maxsplit=1)
            panic = re.fullmatch(r'/panic(?:@([A-Za-z0-9_]+))?', cmd[0], re.I) if cmd else None
            if (panic and not outgoing and not update.get('_catchup') and not update.get('_edited')
                    and update.get("message") and self.owner_id and str(sender.get("id"))==str(self.owner_id)
                    and (not panic[1] or panic[1].lower()==str(self.username).lower())):
                self.owner_control()
            return
        admission = freeze.generation(getattr(self,"tree",None), conversation, self_id)
        native=message.get("message_id")
        if native and getattr(self,"tree",None):
            status=revisions.status(self.tree,getattr(self.rooms,"account",""),conversation,native)
            if status and status[0]<0:
                return
        self.last_incoming[conversation] = int(message.get("message_id") or 0)
        created = message.get("forum_topic_created")
        if isinstance(created, dict) and created.get("name"):
            # Служебное сообщение создания темы: имени больше взять неоткуда —
            # getForumTopics ботам не дают.
            self._topic_names[(chat_id, int(message.get("message_thread_id")
                                            or 0))] = str(created["name"])
        replied_topic = ((message.get("reply_to_message") or {})
                         .get("forum_topic_created") or {})
        if thread_id and replied_topic.get("name"):
            self._topic_names[(chat_id, thread_id)] = str(replied_topic["name"])
        if thread_id:
            topic = self._topic_names.get((chat_id, thread_id))
            saved_title = str(self.rooms.meta(conversation).get("title") or "")
            title = f"{title} · {topic}" if topic else (saved_title or f"{title} · тема {thread_id}")
        self.rooms.describe(conversation, title=title, is_dm=is_dm,
                            sender=(sender_name, str(sender.get("id") or "")))
        self.contacts.note(str(sender.get("id") or ""), name=sender_name,
                           username=str(sender.get("username") or ""), kind="user")
        if not is_dm:
            self.contacts.note(chat_id, name=str(chat.get("title") or title),
                               kind=str(chat.get("type")))
        text = str(message.get("text") or "").strip() or _placeholder(message)
        if not text:
            return
        edited = bool(update.get("edited_message") or update.get("edited_channel_post")
                      or update.get("_edited"))
        media = {}
        if telegram_media.item(message):
            media['media_source']=telegram_media.source(message)
            try:
                media.update(telegram_media.persist(self.client,self.tree,conversation,message))
            except ValueError as exc:
                media['media_error']=str(exc)
            except Exception:
                media['media_error']='Сервер подключения Telegram ещё не передаёт файлы — нужно обновить шлюз.' if getattr(self.client,'_proxy_media_status',None)=='upgrade_required' else 'Вложение пока не загрузилось из Telegram. Повторяю автоматически, когда появится связь.'
                if not freeze.blocked(self.tree,conversation,mid=native,account=self_id,generation=admission):
                    telegram_media.defer(self.tree,conversation,message)
        if freeze.blocked(getattr(self,"tree",None),conversation,mid=native,account=self_id,generation=admission):
            return
        self.rooms.record(conversation, text, outgoing=outgoing, sender=sender_name,
                          source_id=str(message.get("message_id") or ""),
                          ts=float(message.get("date") or 0) or None, edited=edited,
                          edit_ts=message.get("edit_date") or 0,
                          historical=bool(update.get('_history') or update.get('_catchup')), media=media,
                          reply=message.get('reply_to_message'), sender_id=str(sender.get('id') or ''),
                          capture=(lambda row: self.inputs.capture(
                              row, room=conversation, sender_id=str(sender.get('id') or ''),
                              owner_id=self.owner_id, is_dm=is_dm, title=title,
                              telegram_group=chat.get('type') in ('group', 'supergroup'),
                              input_text=(str(message.get('text') or message.get('caption') or '')
                                          if ('voice' in message or 'audio' in message) else text)))
                          if self._capture_allowed(update, message, outgoing=outgoing,
                              edited=edited, is_dm=is_dm, sender_id=str(sender.get('id') or '')) else None)
        if outgoing or edited or update.get("_history"):
            return
        sender_id = str(sender.get("id") or "")
        import phone_entry
        if phone_entry.handle(self, update, message):
            return
        autonomous = re.fullmatch(r'/(pause|resume)(?:@([A-Za-z0-9_]+))?', str(message.get('text') or '').strip(), re.I)
        if autonomous:
            # Retired global commands are never forwarded to the model.
            return
        # Control has priority over wake, busy turns and model admission. Match
        # the authenticated bot username; a command for another bot is inert.
        command = str(message.get('text') or '').strip().split(maxsplit=1)
        panic = re.fullmatch(r'/panic(?:@([A-Za-z0-9_]+))?', command[0], re.I) if command else None
        if panic and (not panic[1] or panic[1].lower() == str(self.username).lower()):
            if not self.owner_id or sender_id != str(self.owner_id):
                return
            try:
                if self.owner_control is None: raise RuntimeError("native control unavailable")
                self.owner_control()
            except Exception as exc:
                self.client.call("sendMessage", chat_id=chat_id, text=f"Остановка не подтверждена: {exc}")
            return
        if update.get('_catchup'):
            return
        import owner_stop
        if owner_stop.paused():
            return  # Archive already persisted. Resume must not replay mentions.
        if not (is_dm or self._addressed(message)):
            return
        if not self.is_allowed(sender_id):
            # ⚠ ГЛАВНЫЙ ГЕЙТ ПРОДУКТА, которого здесь не было вовсе.
            # Имя бота от BotFather публично и ищется поиском в Telegram. Любой
            # посторонний, написавший боту «привет», запускал на компьютере
            # владельца полноценный ход агента: вызов модели с префиксом ~19к
            # токенов, неограниченный тул-цикл и руки shell, fs_write, git,
            # restart_self, manage_service, computer. owner_id при этом был не
            # гейтом, а ярлыком — он читался ПОСЛЕ запуска хода, только чтобы
            # выбрать аудиторию. Ни белого списка, ни лимита частоты не было.
            # Сообщение по-прежнему ложится в память (агент видит, что ему
            # писали), но ход от него не идёт.
            if sender_id not in self._muted:
                self._muted.add(sender_id)
                log.warning("сообщение от %s (%s) записано, но хода не будет: "
                            "запускать ход может только владелец "
                            "(telegram.allow_from=%s)", sender_name, sender_id,
                            self.allow_from)
            return
        hook = self.on_incoming
        if hook is not None:
            try:
                hook(chat_id=conversation, text=text, sender=sender_name,
                     sender_id=sender_id, is_dm=is_dm, title=title,
                     message_id=str(message.get("message_id") or ""),
                     ts=float(message.get("date") or 0) or None)
            except Exception:
                log.debug("крючок приёма (уведомления) упал [%s]", conversation, exc_info=True)
        with self._queue_lock:
            self._wake_senders[conversation] = (sender_name, sender_id)
            # 07.10: приоритетная реплика (префикс в начале) поднимает следующий
            # ход чата с баннером; флаг ест и не-владелец, если гейт пустил.
            urgent, gist = addressing.split_priority(text)
            if urgent:
                self._wake_priority[conversation] = True
                self._wake_priority_gist[conversation] = str(gist)[:600]
                rows = self._wake_priority_rows.setdefault(conversation, [])
                source_id = self.inputs.key(conversation, message.get('message_id') or message.get('date') or '',
                                            self.rooms.account)
                if not any(row['id'] == source_id for row in rows):
                    rows.append({'id': source_id, 'sender': sender_name, 'sender_id': sender_id, 'gist': gist})
        self._enqueue(conversation, urgent=urgent)

    def discard_pending(self) -> None:
        """Keep the archive; discard automatic wakes accumulated before pause."""
        self.inputs.discard_unbound()
        with self._queue_lock:
            self._pending.clear(); self._pending_set.clear()
            getattr(self, '_arrival', {}).clear()
            self._wake_senders.clear(); self._wake_priority.clear()
            self._wake_priority_gist.clear(); self._wake_priority_rows.clear()

    def refresh_admission(self, tg: dict) -> None:
        """Apply the owner's changed sender policy to future ingress, never replay history."""
        mode = str(tg.get('allow_from') or 'owner').strip().lower()
        if mode not in ('owner', 'listed', 'any'):
            mode = 'owner'
        allowed = {str(value).strip() for value in tg.get('allowed_ids') or [] if str(value).strip()}
        if mode == self.allow_from and allowed == self.allowed_ids:
            return
        self.allowed_ids = allowed
        self.allow_from = mode
        self._muted.clear()
        log.info('допуск Telegram применён без перезапуска: %s', mode)

    def is_allowed(self, sender_id, *, policy=None) -> bool:
        """Может ли этот человек ЗАПУСТИТЬ ход. Владелец — всегда.

        `telegram.allow_from`: "owner" (по умолчанию) — только владелец;
        "listed" — владелец и `telegram.allowed_ids`; "any" — кто угодно (так
        было до 03.09; оставлено как явное, названное владельцем решение).
        """
        ident = str(sender_id or "")
        mode, listed = self.allow_from, self.allowed_ids
        if policy is not None:
            # Recovery checks the on-disk policy too: the watcher can be a tick behind.
            mode = str(policy.get('allow_from') or 'owner').strip().lower()
            listed = {str(x).strip() for x in policy.get('allowed_ids') or []}
        if mode == "any":
            return True
        if self.owner_id and ident == str(self.owner_id):
            return True
        if mode == "listed" and ident in listed:
            return True
        # 1.2.5: впущенные владельцем рукой `admit` (telegram/admitted.json, пишет харнесс).
        # Впуск — прямое слово владельца об этом человеке; без этого `admit` ничего не открывал.
        try:
            import owner_circle
            if ident and ident in owner_circle.admitted_ids(self.rooms.tree):
                return True
        except Exception:
            log.debug("список впущенных не прочитался", exc_info=True)
        if not self.owner_id and self.allow_from == "owner":
            # owner_id не задан: владельца в Telegram нет вовсе, и «только
            # владелец» означает «никто». Это честнее, чем «кто угодно», и уже
            # названо предупреждением при старте транспорта.
            return False
        return False

    def _addressed(self, message: dict) -> bool:
        """В группе ход начинается с актуального имени, @username или своего reply.
        Всё остальное она видит памятью, но не отвечает — v1 без самоинициативы.
        07.10 (агент): приоритетный префикс в начале реплики тоже будит ход —
        срочная реплика не должна ждать, пока кто-то догадается @унуть."""
        text = str(message.get("text") or message.get("caption") or "")
        if self.is_named(text):
            return True
        if addressing.split_priority(text)[0]:
            return True
        replied = (message.get("reply_to_message") or {}).get("from") or {}
        own_id = str(self.me.get("id") or "")
        return bool(own_id) and str(replied.get("id") or "") == own_id

    # ----------------------------------------------------------- доставка
    def _before_send(self, chat_id: str = "") -> None:
        """Крючок пульса хода: снять пост «думаю» ровно перед первым словом наружу.

        `chat_id` — куда идёт отправка: пульс снимает пост только в своём чате
        (ревью 25.09, A6 F7). Старый крючок без параметра тоже принимается.
        """
        hook = self.before_send
        if callable(hook):
            try:
                try:
                    hook(chat_id)
                except TypeError:
                    hook()
            except Exception:
                log.debug("крючок before_send отказал", exc_info=True)

    def _send_guard(self):
        import owner_stop
        from telegram_retry import DeliveryCancelled
        if owner_stop.paused() or (getattr(self, '_stop', None) is not None and self._stop.is_set()):
            raise DeliveryCancelled('Отправка остановлена владельцем.')
        guard = getattr(self, 'send_guard', None)
        if guard is not None:
            guard()

    def _cooldown_note(self, peer, method, delay, retries):
        if delay > 0:
            log.warning('Telegram %s: ждём %.1f с, автоматический повтор %d', method, delay, retries)
        if not getattr(self, 'tree', None):
            return
        path = Path(self.tree) / 'memory/.state/telegram-delivery.json'
        try:
            with self._cooldown.lock:
                try: data = json.loads(path.read_text(encoding='utf-8'))
                except (OSError, ValueError): data = {}
                state = 'waiting' if delay > 0 else 'accepted' if delay == 0 else 'cancelled' if delay == -2 else 'failed'
                data[str(peer)] = {'state': state, 'method': method,
                                   'pid': os.getpid(),
                                   'retry_at': time.time() + delay if delay > 0 else 0,
                                   'retries': retries, 'at': time.time()}
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix('.tmp')
                temporary.write_text(json.dumps(data), encoding='utf-8')
                os.replace(temporary, path)
        except Exception:
            log.warning('статус ожидания Telegram не записался', exc_info=True)

    def cooldown_snapshot(self, chat_id):
        peer, _thread = peer_thread(str(chat_id))
        cooldown = getattr(self, '_cooldown', None)
        return cooldown.snapshot(str(peer)) if cooldown else {
            "peer": str(peer), "state": "unknown", "source": "no_observed_deadline", "margin_seconds": 2}

    def _guard_room(self, room, generation=None):
        from deskd import freeze
        from telegram_retry import DeliveryCancelled
        tree = getattr(self,'tree',None)
        account = getattr(getattr(self,'rooms',None),'account',None)
        if freeze.blocked(tree, room, account=account, generation=generation):
            raise DeliveryCancelled('Room frozen or changed')
        return freeze.generation(tree,room,account)

    def _retry_send(self, peer, method, operation, *, room=None, generation=None):
        from telegram_retry import Cooldown, DeliveryCancelled
        with getattr(self, '_cooldown_init_lock', threading.RLock()):
            if not hasattr(self, '_cooldown'):
                def wait(seconds):
                    stop = getattr(self, '_stop', None)
                    if stop is not None:
                        if stop.wait(seconds): raise DeliveryCancelled('Транспорт остановлен.')
                    else: time.sleep(seconds)
                self._cooldown = Cooldown(guard=self._send_guard, notify=self._cooldown_note, wait=wait)
        def confirmed_operation():
            if room:
                self._guard_room(room,generation)
            result = operation()
            if not (result or {}).get('message_id'):
                raise RuntimeError('Telegram не подтвердил id сообщения; доставка не считается принятой.')
            return result
        result, retries = self._cooldown.call(str(peer), method, confirmed_operation)
        return result, retries

    def _intent_scope(self, explicit=''):
        if explicit:
            return str(explicit)
        runs = getattr(getattr(self, 'agent', None), 'run_context', None)
        current = runs.current_run() if runs is not None else None
        if current is not None:
            return current.run_id
        channel = getattr(getattr(self, 'agent', None), '_TURN_CHANNEL', None)
        ctx = channel.get() if channel is not None else None
        if ctx is None:
            return ''
        # Legacy non-durable turns still have a per-turn channel instance.
        if getattr(self, '_intent_channel', None) is not ctx:
            self._intent_scope_id = os.urandom(16).hex()
            self._intent_channel = ctx
        return self._intent_scope_id

    def _delivery_identity(self):
        base = getattr(self.client,'_base','')
        identity_source = [type(self.client).__name__,str(base),str((self.me or {}).get('id') or '')]
        return hashlib.sha256(json.dumps(identity_source).encode()).hexdigest()

    def _once(self, key, method, identity, operation, *, preflight=None, intent=None,
              reconcile_only=False):
        if not key:
            if preflight:
                preflight()
            return operation()
        import hashlib
        from telegram_receipts import in_turn, once
        who = self._delivery_identity()
        payload = {**identity, 'method':method, 'bot':who}
        return in_turn(self.tree, [who, method, intent] if intent else None,
                       lambda: once(self.tree, key, payload, operation, preflight=preflight,
                                    reconcile_only=reconcile_only))

    def _preflight(self, room, generation):
        # The durable reservation can block on disk. Recheck Stop and room
        # generation after it, immediately before the irreversible operation.
        self._send_guard()
        self._guard_room(room, generation)

    def deliver_text(self, chat_id: str, text: str, reply_to: str = "", *, reply_evidence=False,
                     run_id='', delivery_key='', receipt_id=False, authorize=None) -> str:
        if authorize is None:
            import telegram_recovery
            authorize = telegram_recovery.live_guard(self, run_id)
        generation = self._guard_room(chat_id)
        self._before_send(chat_id)
        peer, thread = peer_thread(chat_id)
        target = str(reply_to or "").strip().removeprefix("#")
        if reply_to and (not re.fullmatch(r"[1-9][0-9]{0,9}", target) or int(target) > 2147483647):
            return self.agent.DirectSendRefusal("invalid_reply_address")
        if target and hasattr(self.rooms, "quote_allowed") and not self.rooms.quote_allowed(str(chat_id), target):
            return self.agent.DirectSendRefusal("reply_deleted_or_in_another_topic")
        import hashlib
        scope = self._intent_scope(run_id) if delivery_key else ''
        intent = [scope, str(peer), thread, target, hashlib.sha256(text.strip().encode()).hexdigest()] if scope else None
        # Continuity already persisted one part per receipt. Never silently
        # turn it into several sends acknowledged with just the first ID.
        parts = [text] if receipt_id else _chunks(text)
        from telegram_receipts import PartialDelivery, in_turn
        confirmed = []

        def send_parts():
            archive_note = ""
            cooldown_retries = 0
            for i, part in enumerate(parts):
                params: dict = {"chat_id": peer, "text": part}
                if thread is not None:
                    params["message_thread_id"] = thread
                if i == 0 and target.isdigit():
                    params["reply_parameters"] = {"message_id": int(target),
                                                  "allow_sending_without_reply": False}
                send = None

                def check():
                    nonlocal send
                    self._preflight(chat_id, generation)
                    prepare = getattr(type(self.client), "prepare_message", None)
                    if prepare is not None:
                        try:
                            send = prepare(self.client, dict(params))
                        except ValueError as exc:
                            raise _QuoteRejected(str(exc)) from exc
                        self._preflight(chat_id, generation)
                    else:
                        send = lambda: self.client.call("sendMessage", **params)
                    if authorize is not None:
                        authorize()  # also after quote lookup and after every 429

                try:
                    sent, retries = self._retry_send(peer, 'sendMessage', lambda: self._once(
                        f'{delivery_key}:part:{i}' if delivery_key else '', 'sendMessage',
                        {'peer':str(peer),'thread':thread,'reply_to':target if i==0 else '',
                         'sha256':hashlib.sha256(part.encode()).hexdigest()},
                        lambda:send(), preflight=check), room=chat_id, generation=generation)
                    cooldown_retries += retries
                except _QuoteRejected:
                    return self.agent.DirectSendRefusal("reply_deleted_or_in_another_topic")
                except BotApiError as exc:
                    if exc.permanent:
                        if i:
                            raise  # часть уже ушла — это не «не отправила», пусть видно
                        return self.agent.DirectSendRefusal(
                            f"не отправлено: Telegram отказал навсегда — {exc.description}. "
                            f"Боту можно писать только тем, кто сам ему писал, и только "
                            f"пока не заблокировал.")
                    else:
                        raise
                if receipt_id and not re.fullmatch(r'[1-9][0-9]*', str(sent.get('message_id') or '')):
                    from telegram_receipts import UnknownDelivery
                    raise UnknownDelivery('Invalid Telegram text acceptance ID')
                confirmed.append(sent["message_id"])
                try:
                    self.rooms.record(chat_id, part, outgoing=True,
                                      source_id=str((sent or {}).get("message_id") or ""),
                                      ts=float((sent or {}).get("date") or 0) or None,
                                      **({'reply': {'message_id': int(target)}} if i == 0 and target.isdigit() else {}))
                except Exception:
                    # The peer already accepted this part. A failed local mirror
                    # must not turn its positive receipt into a request to resend.
                    log.exception("Telegram accepted message but local archive failed")
                    import frame_language
                    archive_note = " " + frame_language.text("outbound.result.archive_failed")
            return archive_note, cooldown_retries

        def publish():
            try:
                return send_parts()
            except Exception as exc:
                if 0 < len(confirmed) < len(parts):
                    raise PartialDelivery(confirmed[0], len(confirmed), len(parts)) from exc
                raise

        # A single fence spans the gaps between parts, including an owner
        # stop before the next reservation. Keep the per-part receipts too.
        fence = [self._delivery_identity(), "sendMessage", intent] if intent else None
        result = in_turn(self.tree, fence, publish) if fence else publish()
        if isinstance(result, str):
            return result  # definitive refusal before the first part
        archive_note, cooldown_retries = result
        first_id = confirmed[0]
        self.sent_now.append((str(chat_id), str(text)))
        observation = getattr(self.agent, 'addressed_replies', None)
        current = self.agent.run_context.current_run() if hasattr(self.agent, 'run_context') else None
        observed_run = run_id or (current.run_id if current is not None else '')
        if reply_evidence and observation is not None:
            observation.safe_accepted(self.tree, observed_run, chat_id, first_id,
                                      delivery_key='telegram:' + str(chat_id) + ':' + str(first_id))
        if receipt_id:
            return str(first_id)
        label = str(self.rooms.meta(chat_id).get("title") or "") \
            or self.contacts.label(peer)
        extra = (f", частей {len(parts)}" if len(parts) > 1 else "") + (", после ожидания Telegram" if cooldown_retries else "")
        destination = f" [chat_id={chat_id}]" if reply_evidence else ""
        return f"Отправлено → {label} (Telegram, id {first_id}{extra}){destination}{archive_note}"

    def deliver_file(self, path: Path, *, chat_id: str, caption: str = "",
                     media_kind: str = "document", voice_note: bool = False, delivery_key='',
                     receipt_id=False, reconcile_only=False, authorize=None) -> str:
        if authorize is None:
            import telegram_recovery
            authorize = telegram_recovery.live_guard(self)
        if reconcile_only and not delivery_key:
            raise ValueError('Reconciliation requires an exact delivery key')
        generation = self._guard_room(chat_id)
        self._before_send(chat_id)
        peer, thread = peer_thread(chat_id)
        method, field = {"photo": ("sendPhoto", "photo"),
                         "audio": ("sendAudio", "audio"),
                         "video": ("sendVideo", "video")}.get(
            str(media_kind or "document"), ("sendDocument", "document"))
        if voice_note:
            method, field = "sendVoice", "voice"
        try:
            import hashlib
            identity = {}
            if delivery_key:
                with Path(path).open('rb') as content:
                    digest = hashlib.file_digest(content,'sha256').hexdigest()
                identity = {'peer':str(peer),'thread':thread,'caption':hashlib.sha256(caption.encode()).hexdigest(),
                            'sha256':digest}
            scope = self._intent_scope() if delivery_key else ''
            def check():
                self._preflight(chat_id, generation)
                if authorize is not None:
                    authorize()
            sent, retries = self._retry_send(peer, method, lambda: self._once(delivery_key, method, identity,
                lambda: self.client.upload(method, field, Path(path), chat_id=peer, message_thread_id=thread,
                                           caption=(caption or "")[:_CAPTION_LIMIT] or None),
                preflight=check, reconcile_only=reconcile_only,
                intent=[scope, identity] if scope else None), room=chat_id, generation=generation)
        except BotApiError as exc:
            if exc.permanent:
                return self.agent.DirectSendRefusal(
                    f"файл не отправлен: Telegram отказал — {exc.description}.")
            else:
                raise

        if receipt_id and not re.fullmatch(r'[1-9][0-9]*', str(sent.get('message_id') or '')):
            from telegram_receipts import UnknownDelivery
            raise UnknownDelivery('Invalid Telegram media acceptance ID')
        note = f"[файл] {Path(path).name}" + (f"\n{caption}" if caption else "")
        try:
            visual = telegram_media.outbound(self.tree, Path(path), media_kind=media_kind)
        except Exception:
            log.exception('Отправленный файл не сохранён для просмотра в чате')
            visual = {'media_error': 'Telegram принял файл; локальная копия для просмотра недоступна.'}
        archive_note = ""
        try:
            self.rooms.record(chat_id, note, outgoing=True,
                              source_id=str((sent or {}).get("message_id") or ""), media=visual)
        except Exception:
            log.exception("Telegram accepted file but local archive failed")
            import frame_language
            archive_note = " " + frame_language.text("outbound.result.archive_failed")
        if receipt_id:
            return str(sent['message_id'])
        return (f"Отправлен файл → {self.contacts.label(chat_id)} "
                f"(id {(sent or {}).get('message_id')})" + (" — после ожидания Telegram" if retries else "") + archive_note)

    def typing(self, chat_id: str) -> None:
        peer, thread = peer_thread(chat_id)
        try:
            self.client.call("sendChatAction", chat_id=peer,
                             message_thread_id=thread, action="typing")
        except Exception:
            pass                        # индикатор — не повод для шума

    # ------------------------------------------------------- пост «думаю…» (F)
    # Служебный пост о ходе (turn_pulse.TurnPulse): отправляется МИМО памяти агента —
    # это не его слово, а плашка транспорта, и в ленту она не пишется.
    def post_status(self, chat_id: str, text: str) -> int | None:
        self._guard_room(chat_id)
        peer, thread = peer_thread(chat_id)
        params: dict = {"chat_id": peer, "text": text, "disable_notification": True}
        if thread is not None:
            params["message_thread_id"] = thread
        sent = self.client.call("sendMessage", **params)
        mid = (sent or {}).get("message_id") if isinstance(sent, dict) else None
        return int(mid) if mid else None

    def edit_status(self, chat_id: str, message_id: int, text: str) -> bool:
        self._guard_room(chat_id)
        peer, _thread = peer_thread(chat_id)
        self.client.call("editMessageText", chat_id=peer, message_id=int(message_id), text=text)
        return True

    def delete_status(self, chat_id: str, message_id: int) -> bool:
        peer, _thread = peer_thread(chat_id)
        self.client.call("deleteMessage", chat_id=peer, message_id=int(message_id))
        return True

    def is_last_message(self, chat_id: str, message_id: int) -> bool:
        """Пост ещё последний в комнате: после него никто не писал и агент не отвечал."""
        last_in = int(self.last_incoming.get(str(chat_id), 0) or 0)
        return last_in < int(message_id) and not any(c == str(chat_id) for c, _ in self.sent_now)


# --------------------------------------------------------------------------- #
#  Крючки: маршрутизатор поверх desk-транспорта
# --------------------------------------------------------------------------- #

def install(agent_mod, desks, bot: BotTransport) -> None:
    """Встроить бота в `agent._TELETHON` ПОВЕРХ крючков окна.

    Правило одно: адрес комнаты окна (`window`, `window-<hex>`, имя комнаты,
    имя владельца) — окно, любой числовой Telegram-адрес — бот, неизвестное
    имя — резолв по контактам бота. `desks` — все комнаты окна
    (`transport.Desks`); `desks.default` — комната по умолчанию.
    """
    hooks = agent_mod._TELETHON
    desk_hooks = dict(hooks)            # то, что положил transport.install
    desk = desks.default

    def _tool_key():
        context = getattr(agent_mod, "_TOOL_EXECUTION", None)
        current = context.get() if context is not None else None
        return str((current or {}).get("idempotency_key") or "")

    def _is_desk(ref) -> bool:
        ref = str(ref or "").strip()
        return ref in ("", desk.speaker) or desks.find(ref) is not None

    def _reply(chat_id, text, reply_to="") -> str:
        if _is_desk(chat_id):
            return desk_hooks["reply"](chat_id, text, reply_to)
        return bot.deliver_text(str(chat_id), str(text), str(reply_to or ""), reply_evidence=True,
                                **({"delivery_key": key} if (key := _tool_key()) else {}))

    def _send_message(to, text) -> str:
        # ⚠ Владелец окна и человек в Telegram — ОДИН И ТОТ ЖЕ человек с двумя
        # каналами, и имя между ними двусмысленно. Первый живой прогон это доказал:
        # «владелец» совпал с именем окна, реплика легла в окно, а расписка без канала
        # позволила ей отчитаться «второй транспорт дышит». Правило теперь такое:
        # send_message — рука ДОТЯНУТЬСЯ, поэтому известный Telegram-контакт
        # предпочитается окну; окно достаётся адресам самого окна и владельцу,
        # которого бот (ещё) не видел. Канал в любом случае назван распиской.
        ref = str(to or "").strip()
        if ref == "" or desks.find(ref) is not None and is_room(ref):
            return desk_hooks["send_message"](to, text)
        target = ref if is_telegram_key(ref) else bot.contacts.resolve(ref)
        if target:
            return bot.deliver_text(target, str(text), **({"delivery_key": key} if (key := _tool_key()) else {}))
        if _is_desk(ref):
            return desk_hooks["send_message"](to, text)
        return agent_mod.DirectSendRefusal(
            f"не отправлено: «{ref}» через бота не известен. Бот пишет только тем, "
            f"кого видел (они писали ему или в общий чат); разыскивать людей по "
            f"имени, как раньше, здесь нечем.")

    def _send_file(path, caption="", to="", media_kind="document",
                   voice_note=False) -> str:
        ref = str(to or "").strip()
        if not ref:
            active = agent_mod._active_chat()
            ref = str(active) if active is not None else desk.stream
        if is_room(ref):
            return desk_hooks["send_file"](path, caption, to, media_kind, voice_note)
        # Тот же порядок, что у send_message: Telegram-контакт раньше имени окна.
        target = ref if is_telegram_key(ref) else bot.contacts.resolve(ref)
        if not target:
            if _is_desk(ref):
                return desk_hooks["send_file"](path, caption, to, media_kind,
                                               voice_note)
            return agent_mod.DirectSendRefusal(
                f"файл не отправлен: адресата «{ref}» бот не видел.")
        src = Path(str(path))
        if not src.is_file():
            return f"Нет файла {path}."
        return bot.deliver_file(src, chat_id=target, caption=str(caption or ""),
                                media_kind=str(media_kind or "document"),
                                voice_note=bool(voice_note),
                                **({"delivery_key": key} if (key := _tool_key()) else {}))

    def _fetch_context(chat_id, limit: int = 50) -> str:
        if str(chat_id).startswith('-') and hasattr(agent_mod, 'group_compaction'):
            from localharness import group_tape
            ctx = agent_mod._TURN_CHANNEL.get()
            if str(chat_id) != getattr(ctx, 'chat_id', ''):
                raise ValueError('telegram_peer_mismatch')
            return group_tape.explicit_read(bot.rooms, str(chat_id), limit,
                                            source=getattr(ctx, 'telegram_group_source', ''))
        if _is_desk(chat_id):
            return desk_hooks["fetch_context"](chat_id, limit)
        lines = bot.rooms.lines(str(chat_id), int(limit))
        return "\n".join(lines) if lines else "(пусто)"

    def _read_chat(chat_ref, limit: int = 30) -> str:
        ref = str(chat_ref or "").strip()
        if _is_desk(ref):
            return desk_hooks["read_chat"](chat_ref, limit)
        target = ref if is_telegram_key(ref) else bot.contacts.resolve(ref)
        if not target:
            return "(такого чата не найдено — бот видит только тех, кто ему писал)"
        lines = bot.rooms.lines(target, int(limit))
        if not lines:
            return ("(архив этого чата пуст: бот помнит только то, что пришло при "
                    "нём — истории до его прихода Telegram ботам не отдаёт)")
        return "\n".join(lines)

    def _read_other_chat(chat_ref, limit=30):
        # The frame names this hook, not the retained legacy read_chat.
        # A group preview can open a neighbour, never an owner window or DM.
        from localharness import group_tape
        ctx = agent_mod._TURN_CHANNEL.get()
        ref = str(chat_ref or '').strip()
        match = re.fullmatch(r'(-[1-9][0-9]*)#(?:topic|thread):([1-9][0-9]*)', ref)
        if match:
            ref = f'{match[1]}__topic__{match[2]}'
        if not ref.startswith('-') and _is_desk(ref):
            return desk_hooks['read_other_chat'](ref, limit)
        target = ref if ref.startswith('-') else bot.contacts.resolve(ref)
        if not target:
            raise ValueError('telegram_chat_unavailable')
        if not getattr(ctx, 'owner_audience', False):
            if (getattr(ctx, 'is_dm', True) or peer_thread(ctx.chat_id)[0] != peer_thread(target)[0]
                    or getattr(ctx, 'telegram_group_source', '') != 'botapi:' + bot.rooms.account):
                raise ValueError('telegram_peer_mismatch')
        return group_tape.explicit_read(bot.rooms, target, limit,
                                        source=getattr(ctx, 'telegram_group_source', ''))

    def _search_chats(query: str) -> str:
        rows = bot.contacts.search(query, limit=10)
        head = desk_hooks["search_chats"](query)
        if head and not head.startswith("("):
            rows = [head] + rows          # комнаты окна — первыми
        return "\n".join(rows) if rows else "(ничего не найдено)"

    def _search_private(query: str, limit: int = 20) -> str:
        needle = str(query or "").strip().lower()
        if not needle:
            return "Нужна непустая строка поиска."
        hits: list[str] = []
        desk_part = desk_hooks["search_private_messages"](query, limit)
        if desk_part and not desk_part.startswith("("):
            hits.append(desk_part)
        for cid in bot.rooms.dm_archives():
            label = bot.contacts.label(cid)
            for line in bot.rooms.lines(cid, 2000):
                if needle in line.lower():
                    hits.append(f"[{label}] {line}")
        if not hits:
            return "(ничего не найдено)"
        return "\n".join(hits[-max(1, int(limit)):])

    def _get_id(name_or_username):
        ref = str(name_or_username or "").strip()
        if _is_desk(ref):
            return desk_hooks["get_id"](ref) or desk.stream
        return bot.contacts.resolve(ref)

    def _react(chat="", message_id=0, emoji="", remove=False) -> str:
        target = str(chat or "").strip() or str(agent_mod._active_chat() or "")
        if _is_desk(target):
            return "В окне реакций нет — скажи словами."
        peer, _thread = peer_thread(target)   # реакция висит на сообщении, тема не нужна
        try:
            bot.client.call("setMessageReaction", chat_id=peer,
                            message_id=int(message_id),
                            reaction=([] if remove else
                                      [{"type": "emoji", "emoji": str(emoji)}]))
        except BotApiError as exc:
            return f"Реакция не прошла: {exc.description}"
        return "Сняла реакцию." if remove else f"Поставила {emoji}."

    def _update_profile(about="", first_name="", last_name="") -> str:
        done = []
        name = " ".join(x for x in (str(first_name or "").strip(),
                                    str(last_name or "").strip()) if x)
        try:
            if name:
                bot.client.call("setMyName", name=name[:64])
                bot.refresh_identity()
                done.append(f"имя → «{name[:64]}»")
            if str(about or "").strip():
                bot.client.call("setMyShortDescription",
                                short_description=str(about).strip()[:120])
                done.append("описание обновила")
        except BotApiError as exc:
            return f"Профиль бота не обновился: {exc.description}"
        return ("Готово: " + ", ".join(done)) if done else "Нечего менять."

    def _set_avatar(path) -> str:
        return ("У бота аватар меняется только руками владельца через BotFather "
                "(/setuserpic) — этой руки у меня здесь честно нет.")

    def _transport_state() -> dict:
        return {"connected": bot.connected(), "intentional_window": False}

    hooks.update({
        "reply": _reply,
        "send_message": _send_message,
        "send_file": _send_file,
        "fetch_context": _fetch_context,
        "read_chat": _read_chat,
        "read_other_chat": _read_other_chat,
        "search_chats": _search_chats,
        "search_private_messages": _search_private,
        "get_id": _get_id,
        "find_telegram_id": _get_id,
        "resolve_entity": _get_id,
        "send_reaction": _react,
        "update_profile": _update_profile,
        "is_named": bot.is_named,
        "set_profile_photo": _set_avatar,
        "transport_state": _transport_state,
    })
    # Вступить/выйти (1.2.5): только у транспорта своего аккаунта (MTProto) — бот сам в
    # группу не входит. Без крючка рука дерева честно отвечает «hook недоступен».
    for name in ("join_chat", "leave_chat"):
        fn = getattr(bot, name, None)
        if callable(fn):
            hooks[name] = fn
    log.info("транспорт: бот встроен поверх окна (%d крючков)", len(hooks))
