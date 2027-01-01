# -*- coding: utf-8 -*-
"""Локальный харнесс — руннер v1: в окне (и в Telegram-боте) идёт ЕЁ ход.

Порт как есть. Руннер не воспроизводит её ход, а запускает её собственный —
`agent.voice_turn_envelope`, тот самый, которым живёт агент на сервере:

  * руки — все её (recall, дневник, желания, файлы, мастерская, shell, коддинг…),
    выданные её же сборщиком `offered_tools_for` (контракт A1: список один на всех);
  * тул-цикл — её: расписки, чекпойнты, exact-once, потолки, честные ошибки рук;
  * кадр — её `frame_shadow` (K‖E‖A стабильны и кэшируются, T — подвижный хвост);
  * память — её (`memory_life`, recall-индекс, дневник, досье, леджер желаний);
  * прожитый ход, `runs/`, `turns.jsonl`, `llm_calls.jsonl` — пишет она сама, в тех
    же форматах, которые окно уже читает.

Наша работа — три шва, ни строчки её кода:
  1. ОКНО (`transport.py`) — окно вложено в `agent._TELETHON` вместо Telethon;
  2. БОТ (`botapi.py`, опция) — Telegram Bot API поверх: один токен от BotFather
     вместо номера/api_id/api_hash, маршрутизатор по адресу (window → окно,
     числовые id → бот);
  3. КОНФИГ (`boot.py`) — helene.json кладётся туда, где дерево его читает.

Организм ОДИН: у окна и бота общая память, общий кадр, общие желания. Ходы идут
строго по одному — очередь здесь, а не в её дереве.

Запуск (оболочкой): python runner.py --config <путь к helene.json>
Дерево данных — из PRAXIS_DESK_TREE (кладёт оболочка) или из `tree` конфига.
"""
from __future__ import annotations

import argparse
import contextlib
from contextvars import ContextVar
import datetime as dt
import json
import logging
import os
import platform
import re
import shutil
import sys
import time
from pathlib import Path
# Desktop and server supervisors launch this file directly, from the profile directory.
_harness_dir = Path(__file__).resolve().parent
sys.path[:0] = [str(_harness_dir), str(_harness_dir.parent)]
from localharness import boot, desktop_layout, machine_words, product_notices
import body
import botapi
import telegram_inputs
import broker
import modes
import transport
import continuity
import control_watch
import voice
import alarm_clock
import forge_events
import updates
import owner_stop
import queue_scan
import run_trigger
import vision_policy

# Уровень лога — ручкой, а не константой: две главные глухоты продукта (квитанция
# читателя не пишется; сторож живых файлов сдох) диагностировались строками
# log.debug при жёстко прибитом INFO, то есть в собранном владельцем архиве логов
# от них не оставалось ни строки.
_LOG_LEVEL = (os.environ.get("HELENE_LOG") or "INFO").strip().upper()
if _LOG_LEVEL not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
    _LOG_LEVEL = "INFO"
logging.basicConfig(level=_LOG_LEVEL,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("frame.runner")

STREAM = "window"          # комната окна: ключ архива memory/groups/window.jsonl
_INITIAL_FILES = ContextVar("helene_initial_files", default=None)
_POLL_SEC = 1.0
_HEARTBEAT_SEC = 10.0

_agent = None          # её дерево, загруженное в этот процесс
_CODE_CONTEXT = {}
_life = None           # memory_life — память дерева
_refresh_care = None   # serialized background refresh, owned by main lifecycle
_desk: transport.Desk | None = None      # комната окна по умолчанию (`window`)
_desks: transport.Desks | None = None    # все комнаты окна (задача A §3)
_bot = None            # botapi.BotTransport | None
_status_message = False  # telegram.status_message: пост «думаю…» у долгого хода (turn_pulse)
_speaker = "владелец"
_title = "Hélène"
_agent_name = "Агент"
_tree: Path | None = None
#: The selected agent's config home (incl. kit-birth.json), NOT the program.
_install_root: Path | None = None
#: Старт процесса — её `sleep.due` не будит сон раньше десяти минут после него.
_STARTED_AT = time.time()
#: Как часто спрашивать её `sleep.due`. У неё тик — 30 минут; в издании сон ещё ждёт
#: тишины владельца (`_SLEEP_IDLE_SEC`), и в двухчасовом окне тишину надо успеть поймать.
_SLEEP_CHECK_SEC = float(os.getenv("PRAXIS_SLEEP_CHECK_SEC", "300") or 300)
#: Сон начинается, только если владелец молчит столько (ревью 26.09, W3 S1): пока идёт
#: сон, агент не отвечает — ни в окне, ни в Telegram, записки ждут его конца.
_SLEEP_IDLE_SEC = float(os.getenv("PRAXIS_SLEEP_IDLE_MIN", "20") or 20) * 60.0
#: Когда владелец в последний раз был рядом: начало или конец любого хода, кроме сна.
_LAST_ACTIVITY = [time.time()]
#: Как часто обслуживать заявки на пересборку индекса памяти (`_recall_care_forever`).
_RECALL_CARE_SEC = float(os.getenv("PRAXIS_RECALL_CARE_SEC", "900") or 900)
#: Слышит ли этот процесс (`voice.apply` на старте): голосовое из окна расшифровывается
#: только когда слух поднят, иначе — строка с причиной, а не тихая потеря.
_voice_state: dict = {"ready": False, "why": "голос ещё не поднимался"}
#: Код выхода «перезапусти меня» (26.09): надзор — окно или служба — поднимает движок
#: сразу и с перечитанными настройками, без лестницы пауз. Тот же номер знают
#: `shell/src/main.rs` и `svc/src/main.rs`.
RESTART_EXIT_CODE = 42
# Дерево занято другой живой копией кода агента (замок harness.lock). Свой код,
# не 3: для оболочки 3 — «конфиг/раскладка, перезапуск не поможет», а здесь
# помогает — надо подождать и попробовать снова (shell/main.rs::watch_children).
TREE_BUSY_EXIT_CODE = 4
TREE_BUSY_WAIT_SEC = 20
_restart_wanted = [False]
#: Ход начал сам владелец своими словами (27.09) — см. `_run_turn` и руку update_request.
_owner_words = [False]
_STARTED_UTC = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
_continuity = None
_alarms = None
_reflection = None
_forge_events = None
_self_review = None
_busy: dict = {"busy": False, "run": "", "since": 0.0, "chat_id": ""}
_mode: dict = {}       # картина режима (modes.resolve) — едет в анатомию
_deliver_unspoken = True   # agent.deliver_unspoken в helene.json; см. _turn_in_window


def _frame_word(key, legacy, **values):
    language = getattr(_agent, 'frame_language', None)
    if getattr(_agent, 'FRAME_TEXT_BOUNDARIES_API', 0) == 1 and language:
        return language.text(key, **values)
    return legacy.format_map(values) if values else legacy


def _frame_pinned(function):
    from functools import wraps
    @wraps(function)
    def invoke(*args, **kwargs):
        language = getattr(_agent, 'frame_language', None)
        with (language.pin() if getattr(_agent, 'FRAME_TEXT_BOUNDARIES_API', 0) == 1 and language else contextlib.nullcontext()):
            return function(*args, **kwargs)
    return invoke


def _birth_prefixes():
    language = getattr(_agent, 'frame_language', None)
    if getattr(_agent, 'FRAME_TEXT_BOUNDARIES_API', 0) == 1 and language:
        return tuple(dict.fromkeys([_BIRTH_PREFIX, *(language.catalog(code)['native.runner.birth_prefix'] for code in language.LANGUAGES)]))
    return _BIRTH_PREFIX


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _load_tree(code_dir: Path, tree: Path, cfg: dict, *, upgrade=False):
    """Поднять дерево агента в этом процессе.

    Порядок здесь не косметический:
      1. PRAXIS_BASE и ручки — ДО импорта: половина модулей читает среду на импорте;
      2. sitecustomize — LF-шим порта (на POSIX no-op), до любых записей;
      3. судьба `.env` рядом с кодом — тоже до импорта: на импорте `agent` зовёт
         `load_dotenv(override=True)`, и чужой файл перекрыл бы конфиг продукта;
      4. импорт `agent`;
      5. ручки ПОВТОРНО — страховка на случай, когда `.env` читать всё же попросили.
    Разбор ловушки — в шапке `boot.py`.
    """
    global _agent, _life, _CODE_CONTEXT
    from localharness.runtime_identity import capture
    _CODE_CONTEXT=capture(Path(__file__).resolve().parents[2],code_dir)
    # С деревом — чтобы КЕАТ личного потока получил абсолютные пути своей политики
    # (boot.keat_knobs); без владельца в Telegram его ручек нет вовсе.
    knobs = boot.env_knobs(cfg, tree=tree)
    os.environ["PRAXIS_BASE"] = str(tree)
    os.environ["HELENE_SKILLS_KIT_ROOT"] = str(boot._RESOURCES)
    # 26.09: рабочая папка руки shell — `workspace/` дома, как и обещает навык
    # home-map. Без этой переменной дерево брало корень дома, а busybox из поставки
    # на `bash -l` и вовсе уходил в профиль владельца (см. agent.tool_shell).
    workspace = Path(tree) / "workspace"
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError:
        log.debug("workspace не завёлся — shell пойдёт из корня дома", exc_info=True)
    os.environ.setdefault("PRAXIS_WORKDIR", str(workspace))
    # The preserved tree may predate local cases. Enable only after the
    # selected agent confirms its own protocol, not on file presence alone.
    boot.apply_env(dict(knobs, PRAXIS_CONTINUITY='0'), where="до импорта")
    sys.path.insert(0, str(code_dir))
    try:
        import sitecustomize  # noqa: F401 — win32 LF-шим, no-op на POSIX
    except Exception:
        log.warning("sitecustomize дерева не загрузился — записи пойдут с CRLF", exc_info=True)
    boot.dotenv_gate(code_dir, cfg)
    from localharness import life_storage
    try:
        life_storage.check_core(code_dir, tree)
    except (RuntimeError, OSError):
        log.exception('Incompatible Life profile; verify offline before starting')
        raise SystemExit(3)
    import logsink
    logsink.attach("praxis")
    import agent
    import memory_life
    if not boot.local_case_protocol(agent):
        if knobs.get('PRAXIS_CONTINUITY') == '1':
            log.warning('PRAXIS_CONTINUITY=0: selected core lacks LOCAL_CASE_PROTOCOL=1 [%s]', code_dir)
        knobs['PRAXIS_CONTINUITY'] = '0'
    boot.apply_env(knobs, where="после импорта")
    try:
        life_storage.start(code_dir, tree, cfg, upgrade=upgrade)
    except (RuntimeError, OSError, ValueError):
        log.exception('Life startup failed; verify the selected profile offline')
        raise SystemExit(3)
    _agent, _life = agent, memory_life
    import owner_context
    owner_context.configure(memory_life, cfg, tree=tree)
    _publish_fold_policy(tree)
    return agent, memory_life


def _publish_fold_policy(tree: Path) -> None:
    """Publish the loaded core's actual policy, without importing it in the channel."""
    try:
        policy = {"schema": 1, "offer_mode": _life.fold_offer_enabled(),
                  "backstop_hours": _life.FOLD_OFFER_BACKSTOP_HOURS}
        policy["owner"] = getattr(_life, "helene_owner_context", {})
        for kind, place in (("chat", "private"), ("group", "-1")):
            keep, offer, hard, cap = _life.hot_bounds(place)
            policy[kind] = {"keep": keep, "offer_at": offer, "hard_at": hard,
                            "token_cap": cap, "tape_chars": _life.tape_chars_for(place)}
        target = tree / "memory" / ".state" / "fold-policy.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(policy), encoding="utf-8")
        os.replace(temporary, target)
    except Exception:
        log.warning("политика свёртки не передана окну", exc_info=True)


def _dialogue_store():
    # A preserved pre-SQL core has no forks_runtime at all.
    runtime = getattr(_life, 'forks_runtime', None)
    return runtime.active() if runtime is not None else None


def _dialogue(chat_id: str, sidecar: dict | None = None, *, continuation: dict | None = None,
              projection: list | None = None, dm_frame: dict | None = None) -> tuple[list[dict], str]:
    """Разговор ролями: (история, то-на-что-она-отвечает-сейчас).

    Правило ЕЁ раннера, дословно (`_turns_to_dialogue` в mtproto_runner): граница
    проходит по её последней реплике; подряд идущие реплики одного автора склеиваются
    в один блок; она здесь ещё не говорила — ролей нет, и ход идёт сплошным текстом.
    Своя копия правила здесь потому, что живой раннер тащит за собой Telethon целиком,
    а правило — двадцать строк.

    `sidecar` (1.0.0, КЕАТ): сюда кладутся расписки захвата тех же записей теми же
    группами — `history` по блокам ролей, `current` по репликам «сейчас». Только если
    захвачена ВСЯ лента этого хода: сужать её до захваченного хвоста значило бы
    повторить её прод 25.09, где обслуженный вызов нёс одну реплику вместо разговора.
    Не всё захвачено — `sidecar` остаётся пустым, и ход идёт прежним путём с историей.
    """
    if sidecar is not None:
        sidecar.clear()
    if continuation is not None:
        continuation.clear()
    if projection is not None:
        projection.clear()
    store = _dialogue_store()
    rooms = getattr(_bot, 'rooms', None) if re.fullmatch(r'[1-9][0-9]*', str(chat_id)) else None
    try:
        import dialogue_continuity
        import owner_context
        limit = None if continuation is not None else _life.hot_bounds(chat_id)[2]
        archive_lines = []
        with contextlib.ExitStack() as cut:
            # Same lock order as ingress. Filter by the actual Telegram
            # account *before* a tail limit or a native-id-only mirror join.
            if rooms is not None:
                cut.enter_context(rooms._record_lock)
            if store is not None:
                cut.enter_context(store.lock)
            records = (owner_context.telegram_records(_life, chat_id, rooms, limit, proof=dm_frame)
                       if rooms is not None else _life.hot_records(chat_id, limit))
            if store is not None:
                # One SQL cut for the visible source and the generation of FIRST.
                # The legacy state file and flat mirror can predate an authored fold.
                import forks_folds
                frontier = [store.incarnation, forks_folds.boundary(store.db, store.resolve(chat_id))]
            else:
                frontier = _life._load_state(chat_id).get('frontier', []) if continuation is not None else []
                tree = globals().get('_tree')
                if tree is not None and dialogue_continuity.safe_chat(chat_id):
                    count = max(_last_n(chat_id), len(records) + 32)
                    if rooms is not None:
                        archive_lines = [json.dumps(row) for row in rooms.archive_rows(chat_id, count)]
                    else:
                        archive_lines = _tail_lines(Path(tree) / 'memory/groups' / (str(chat_id) + '.jsonl'), count)
            account = rooms.account if rooms is not None else ''
        records = dialogue_continuity.reconcile(records, archive_lines,
            is_room=transport.is_room(chat_id) if archive_lines else False,
            is_dm=bool(_bot.rooms.meta(chat_id).get('is_dm', True)) if archive_lines and globals().get('_bot') is not None else True,
            birth=bool(globals().get('_birth_active', False)),
            recover_missing=not frontier)
        # ⚠ ПОТОЛОК ЛЕНТЫ В ЗНАКАХ (КЕАТ, 12.09). Сто двадцать пять записей — это
        # потолок ПАМЯТИ, а не кадра: замер ядра дал 43,5 тыс. знаков ленты при
        # договорённых 5 500. Свёртка подтянется следом сама (`compact_if_due`), но
        # кадр этого хода обязан уместиться СЕЙЧАС. Для группы потолок свой: там
        # лента — это и есть разговор, и общий порог оставлял от неё десять реплик.
        if continuation is None:
            records = owner_context.window(_life, chat_id, records)
    except Exception:
        if store is not None:
            raise  # A failed SQL read must not silently restore the flat archive.
        log.warning("горячий слой не прочитался [%s] — иду сплошным текстом",
                    chat_id, exc_info=True)
        return [], ""
    admitted = [r for r in records if str(r.get("line") or "").strip()]
    if projection is not None:
        projection.extend(admitted)
    rows = [(r.get("direction") == "out", str(r.get("line") or "")) for r in admitted]
    if not rows:
        return [], ""
    last_self = -1
    for i, (is_self, _text) in enumerate(rows):
        if is_self:
            last_self = i
    # A first-ever conversation also has a FIRST checkpoint. It need not wait
    # for an earlier accepted assistant turn merely to become source-bound.
    history: list[dict] = []
    run_role, run_lines = "", []

    def flush() -> None:
        if run_lines:
            history.append({"role": run_role,
                            "content": (chr(10) * 2).join(run_lines).strip()})

    for is_self, text in rows[:last_self + 1]:
        role = "assistant" if is_self else "user"
        if role != run_role:
            flush()
            run_role, run_lines = role, []
        run_lines.append(text)
    flush()
    current = "\n".join(text for _is_self, text in rows[last_self + 1:])
    if not current.strip():
        return [], ""
    if sidecar is not None:
        refs = [(r.get("meta") or {}).get("keat_occurrence") for r in admitted]
        if all(isinstance(ref, dict) and ref for ref in refs):
            groups: list[list[dict]] = []
            role = None
            for (is_self, _text), ref in zip(rows[:last_self + 1], refs[:last_self + 1]):
                if is_self is not role:
                    groups.append([])
                    role = is_self
                groups[-1].append(dict(ref))
            sidecar.update(history=groups,
                           current=[dict(ref) for ref in refs[last_self + 1:]])
    if continuation is not None and globals().get('_tree') is not None:
        # Same selected records as the renderer, not a second independently
        # sampled history. Frontier/policy changes invalidate first-input reuse.
        try:
            continuation.update(chat=str(chat_id), source=str(Path(_tree).resolve()),
                cache_root=str(Path(_tree) / 'memory/.state/frame_continuation'),
                generation={'frontier': frontier,
                            'bounds': _life.hot_bounds(chat_id),
                            'chars': _life.tape_chars_for(chat_id),
                            'profile': getattr(_life, 'helene_owner_context', {}),
                            'renderer': 'helene-local-dialogue-v2'}, rows=admitted,
                admission={'owner': str(getattr(globals().get('_bot'), 'owner_id', '') or ''),
                           'local_owner': (globals().get('_continuity').owner_stamp()
                                           if globals().get('_continuity') is not None else '')})
            if account:
                continuation['generation']['account'] = account
        except (OSError, ValueError, AttributeError):
            continuation.clear()
    return history, current


def _continuation_snapshot(chat_id):
    source = {}
    _dialogue(chat_id, continuation=source)
    return source


def _selected_media(chat_id, rows, archive):
    """The mirror can add media, never conversation membership or a later revision."""
    addresses = set()
    for row in rows:
        if str(row.get('chat', chat_id)) != str(chat_id):
            continue
        source = str(row.get('source_id') or '')
        native, _, _ = source.partition(':')
        if source and not source.endswith(':delete'):
            addresses.add((native if native.isdecimal() else source,
                           (row.get('meta') or {}).get('revision_order', 0)))
    return [item for item in archive if not item.get('deleted') and
            (str(item.get('source_message_id') or ''), item.get('revision', 0)) in addresses]


def _group_source(chat_id, numbered):
    from localharness import group_tape
    tape, records, media = group_tape.prepare(_life, _bot.rooms, chat_id, numbered=numbered)
    source = dict(chat=chat_id, source=str(Path(_tree).resolve()), rows=records,
                  cache_root=str(Path(_tree) / 'memory/.state/frame_continuation'),
                  exact_dialogue=True, desk_group=True,
                  generation=dict(boundary=tape['boundary'], scope=tape['scope'],
                                  account=tape['botapi_account'], renderer='helene-group-v1'),
                  admission={'owner': str(_bot.owner_id or ''),
                             'local_owner': _continuity.owner_stamp() if _continuity is not None else ''})
    return tape, source, media


def _last_n(chat_id: str = "") -> int:
    import owner_context
    profile = getattr(_life, "helene_owner_context", {})
    if owner_context.is_owner_place(chat_id, profile):
        return int(profile["hard_at"])
    try:
        return max(1, int(os.getenv("PRAXIS_LAST_N", "80") or 80))
    except ValueError:
        return 80


def _conversation(lines, chat_id: str) -> str:
    import owner_context
    rows = [{"line": str(line)} for line in lines]
    if _life is not None:
        rows = owner_context.window(_life, chat_id, rows)
    return "\n".join(r["line"] for r in rows)


# Подсказка в кадр (одобрена владельцем 02.09): слабые модели пишут ответ текстом,
# а под поднятым рычагом reply текст без руки — заметка себе, и слово теряется.
# Идёт в блок runtime continuity кадра через параметр orient, дерево не правится.
_WINDOW_ORIENT = ("Это окно Hélène на компьютере владельца. Слово владельцу уходит "
                  "ТОЛЬКО рукой reply; текст без руки и заметка end_turn — не ответ, "
                  "а запись себе.")
# Кадр дерева обещает агенту автокоммит и автооткат правок в git. В поставке git
# нет вовсе, и обещание — ложь ровно там, где на неё опираются, решаясь править
# свои файлы. Правку кадра дерева делать нельзя, а сказать правду можно здесь:
# ориентир едет в тот же блок runtime continuity.
_NO_GIT_ORIENT = ("В этой сборке нет git: автокоммита правок и автоотката при падении "
                  "НЕТ. Правка файла необратима — снимай копию заранее, если жалко.")
_ORIENT_EXTRA = ""      # заполняется на старте по факту (см. main)


def _room(key: str) -> "transport.Desk":
    """Комната окна по ключу; без реестра комнат — комната по умолчанию."""
    if _desks is not None and transport.is_room(key):
        return _desks.get(key)
    return _desk


def _inbox_target(stem: str) -> str:
    """Адрес записки композера по имени файла: `<stamp>__to__<ключ>.md`.

    Без суффикса и старым ключом (до 10.09.2026) — комната окна по умолчанию; `window-<hex>`
    — другая комната окна; всё прочее — Telegram-комната."""
    return continuity.inbox_target(stem)


_ATTACH_MARK = "[вложения]"
if __package__:
    from . import voice_admission
else:
    import voice_admission
_voice_config_path = None
_voice_signature = None
_recognition = None


def _audio_source(rel):
    if _tree is None:return None
    base=(Path(_tree)/'memory/.control/desk_inbox').resolve()
    source=(base/rel).resolve()
    return source if source.is_relative_to(base) and source.is_file() else None


def _audio_attachment(rel):
    source=_audio_source(rel)
    return voice_admission.is_audio(source) if source is not None else Path(rel).suffix.lower() in _AUDIO_EXT


def _archive_inputs(paths, room, source_id, now=None):
    desk=_room(room)
    for index,path in enumerate(paths):
        kind='audio' if _audio_attachment(path) else ('image' if Path(path).suffix.lower() in _IMAGE_EXT else 'file')
        desk.archive('',outgoing=False,now=now or _now(),source_id=source_id+f'-file-{index}',
                     media_path='memory/.control/desk_inbox/'+str(path).replace('\\','/'),media_kind=kind)


def _prepare_note_voice(path, message, processed):
    _body,attached=_split_attachments(message)
    if not any(_audio_attachment(p) for p in attached):return True
    target=_inbox_target(path.stem)
    _archive_inputs(attached,target if transport.is_room(target) else STREAM,'note:'+path.stem)
    try:_hear_attachments(attached)
    except voice_admission.VoicePending:return False
    Path(str(processed/path.name)+'.voice-admitted').touch()
    return True


def _split_attachments(message: str) -> tuple[str, list[str]]:
    """Подвал `[вложения]` записки окна -> (текст без подвала, пути файлов).

    Канал (deskapp._say) пишет вложения файлами в `desk_inbox/attachments/<stamp>/`
    и называет их в подвале строками `- attachments/<stamp>/<имя> · <mime> · <байт>`.
    Подвал — последний блок записки; всё до него — реплика владельца как есть.
    """
    text = str(message or "")
    idx = text.rfind("\n" + _ATTACH_MARK + "\n") if not text.startswith(_ATTACH_MARK) else 0
    if idx < 0 and text.rstrip() != _ATTACH_MARK:
        return text.strip(), []
    head = text[:idx] if idx > 0 else ""
    tail = text[idx:].split(_ATTACH_MARK, 1)[1]
    paths: list[str] = []
    for line in tail.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        rel = line[2:].split(" · ", 1)[0].strip()
        if rel.startswith("attachments/") and ".." not in rel.split("/"):
            paths.append(rel)
    return head.strip(), paths


_AUDIO_EXT = frozenset({".webm", ".ogg", ".oga", ".opus", ".m4a", ".mp3", ".wav"})

#: Расширения, которые руннер пробует показать модели пикселями (те же типы,
#: что `_MODEL_IMAGE_MIME` дерева). Всё прочее — материал хода, не зрение.
_IMAGE_EXT = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})


def _hear_attachments(paths: list[str]) -> tuple[list[str], list[str]]:
    """Голосовые из окна (0.6.0) -> строки расшифровки; остальные пути — обратно.

    Голосовое — не картинка: модели нечего показывать, ей нужен текст. Поэтому
    запись не едет в медиа-спул, а расшифровывается здесь тем же `media_audio`
    дерева, которым слушаются голосовые из Telegram (переменные ему ставит
    `voice.apply` на старте). Слух не поднят — в реплике остаётся строка с
    причиной: владелец должен видеть, что его не услышали, и почему.
    """
    heard: list[str] = []
    rest: list[str] = []
    for rel in paths:
        if _audio_attachment(rel):
            heard.append(_transcribe_note(rel))
        else:
            rest.append(rel)
    return heard, rest


@_frame_pinned
def _transcribe_note(rel: str) -> str:
    name = Path(rel).name
    if _tree is None:
        raise voice_admission.VoicePending(_frame_word('native.runner._transcribe_note.454', 'Дерево ещё не загружено'))
    inbox = (Path(_tree) / "memory" / ".control" / "desk_inbox").resolve()
    src = (inbox / rel).resolve()
    if inbox not in src.parents or not src.is_file():
        raise voice_admission.VoicePending(_frame_word('native.runner._transcribe_note.458', 'Голосовое не найдено: ')+name)
    return _transcribe_path(src)


def _stt_signature():
    return json.dumps({k:v for k,v in os.environ.items() if k.startswith('PRAXIS_STT_') or k=='PRAXIS_AUDIO_MODEL_DIR'},sort_keys=True)


@_frame_pinned
def _transcribe_path(src: Path) -> str:
    global _voice_state, _voice_signature, _recognition
    from localharness.recognition import Recognition
    if _voice_config_path is None:
        # Direct, already-configured harness callers do not have a desktop
        # config file. Keep their injected recognition path and receipt key.
        def decode(source):
            if not _voice_state.get('ready'):
                raise RuntimeError(_voice_state.get('why') or _frame_word('native.runner.decode.474', 'Распознавание не настроено'))
            import importlib
            from localharness.whisper_residency import install
            module = importlib.import_module('media_audio'); install(module)
            return module.transcribe(source)
        return voice_admission.resolve(src, decode, signature='startup')
    if _recognition is None:
        _recognition = Recognition(_tree, _voice_config_path, boot.read_config_text)
    try:
        ready, signature = _recognition.current()
        _voice_state = {'ready': bool(ready.get('ready')), 'why': str(ready.get('why') or '')}
        _voice_signature = signature
    except Exception as exc:
        _voice_state = {'ready': False, 'why': f'{type(exc).__name__}: {exc}'}
        raise voice_admission.VoicePending(_voice_state['why']) from exc
    # Admission still binds the actual recording and caches its transcript. An
    # unchanged warm configuration performs no model/library readiness scan.
    from localharness import speech_input
    cfg = json.loads(boot.read_config_text(_voice_config_path))
    settings = cfg.get("voice") or {}
    def codex(wav, reserve):
        from localharness import codex_speech, speech_protocol
        model, client = codex_speech.client(cfg, _tree, synthesis=False)
        def check():
            if (speech_protocol.blocked(_tree)
                    or json.loads(boot.read_config_text(_voice_config_path)) != cfg):
                raise InterruptedError('Speech configuration changed or paused')
        check()
        reserve()
        text = client.transcribe(model, wav)
        check()
        return text
    own_window = (src.name.startswith("voice-") and
                  (Path(_tree) / "memory/.control/desk_inbox/attachments").resolve() in src.resolve().parents)
    def notice(enabled):
        if not enabled:
            return _frame_word("media.disabled", "[Распознавание выключено. Запись сохранена.]")
        return _frame_word("media.unavailable", "[Запись сохранена без расшифровки. Проверьте настройки распознавания речи.]")
    return speech_input.recognize(src, _recognition.transcribe, signature=signature,
                                  settings=settings, owner_dm=own_window or speech_input.TELEGRAM_DM.get(),
                                  unavailable=notice, codex=codex)


@_frame_pinned
def _ingest_attachments(paths: list[str], *, chat_id: str, message_id: str,
                        move: bool = True) -> tuple[list, list[str]]:
    """Файлы окна -> медиа-спул дерева (`ingest_path`, перенос) -> ссылки для кадра.

    Дерево кладёт картинку в кадр само (`_media_prompt`: блок `image` рядом с текстом)
    и переключает модель на зрячую до вызова (`llm.vision_model`) — руннеру остаётся
    только положить файл туда, откуда дерево его примет: в спул, с областью `owner`
    (окно — дверь владельца) и адресом этой комнаты. Что не принялось — словами в
    текст хода, а не молча.
    """
    if not paths or _tree is None:
        return [], []
    # Спул спрашиваем у САМОГО дерева (`agent._media_spool`) — тот же объект, что
    # ведёт медиа живого раннера, с его квотами и леджером. Свой `MediaSpool()` —
    # только если дерево его не отдаёт: два спула на одно дерево спорили бы за
    # леджер.
    try:
        if hasattr(_agent, "_media_spool"):
            spool = _agent._media_spool()
        else:
            import importlib
            spool = importlib.import_module("media").MediaSpool()
    except Exception:
        log.warning("медиа-спул недоступен — вложения окна не поедут", exc_info=True)
        return [], [_frame_word('native.runner._ingest_attachments.518', '[вложение не прочитано: {p0} — медиа-спул недоступен]', p0=f'{Path(p).name}') for p in paths]
    inbox = (Path(_tree) / "memory" / ".control" / "desk_inbox").resolve()
    refs, notes = [], []
    for rel in paths:
        src = (inbox / rel).resolve()
        if inbox not in src.parents or not src.is_file():
            notes.append(_frame_word('native.runner._ingest_attachments.524', '[вложение не найдено: {p0}]', p0=f'{Path(rel).name}'))
            continue
        try:
            refs.append(spool.ingest_path(src, kind="photo", chat_id=chat_id,
                                          message_id=message_id, scope="owner", move=move))
        except Exception as exc:  # MediaValidationError и родня — словами
            log.warning("вложение окна отвергнуто спулом [%s]", rel, exc_info=True)
            notes.append(_frame_word('native.runner._ingest_attachments.531', '[вложение не прочитано: {p0} — {p1}: {p2}]', p0=f'{src.name}', p1=f'{type(exc).__name__}', p2=f'{exc}'))
    return refs, notes


@_frame_pinned
def _batch_files(paths: list[str], *, run_id: str) -> list[str]:
    """Файлы окна без слуха и зрения -> папка настоящего хода, агент работает ими руками.

    Слово владельца 01.10: вложения — просто папка хода с артефактами. Копия,
    не перенос: записка и исходник остаются source evidence до обычного sweep-а,
    повтор до checkpoint идемпотентен по содержимому. Одноимённые файлы
    разных записок не заменяют друг друга."""
    if not paths:
        return []
    inbox = (Path(_tree) / "memory" / ".control" / "desk_inbox").resolve()
    try:
        folder = _agent._runs().path(str(run_id or "")) / "files"
        folder.mkdir(parents=True, exist_ok=True)
    except Exception:
        log.warning("папка хода недоступна — файлы названы исходными путями", exc_info=True)
        return [_frame_word('native.runner._batch_files.550', '[файл: {p0} — папка хода недоступна]', p0=f'{Path(p).name}') for p in paths]
    lines: list[str] = []
    for rel in paths:
        src = (inbox / rel).resolve()
        if inbox not in src.parents or not src.is_file():
            lines.append(_frame_word('native.runner._batch_files.555', '[файл не найден: {p0}]', p0=f'{Path(rel).name}'))
            continue
        target = folder / src.name
        import hashlib
        with src.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        def identical(path):
            if not path.is_file():
                return False
            with path.open("rb") as file:
                return hashlib.file_digest(file, "sha256").hexdigest() == digest
        if target.exists() and not identical(target):
            target = folder / (src.stem + "-" + digest[:24] + src.suffix)
        if not identical(target):
            tmp = target.with_name(target.name + ".part")
            shutil.copyfile(src, tmp)
            if not identical(tmp):
                tmp.unlink(missing_ok=True)
                raise ValueError(_frame_word('native.runner._batch_files.573', 'вложение изменилось во время копирования'))
            os.replace(tmp, target)
        lines.append(_frame_word('native.runner._batch_files.575', '[файл хода: {p0}]', p0=f'{target}'))
    return lines


def _cases_enabled():
    return boot.local_case_protocol(_agent) and _agent.work_cases.enabled()


def _drain_owner_inputs(current, messages):
    """Room inputs plus the owner's direct window/DM inputs enter at a safe boundary."""
    work_id = getattr(current, 'work_id', '')
    if ((work_id and (continuity.is_case_id(_agent, work_id) or continuity.is_desk_id(work_id)))
            or (getattr(current, 'kind', '') == 'task_window'
                and (getattr(current, 'goal', '') or '').startswith('linked-window:'))):
        # The private return has no reply route. Leave the owner's note in
        # its own room; it also defers delivery until that ingress is handled.
        return [], lambda: None
    room = str(getattr(current, 'delivery_chat_id', '') or '')
    # A local acceptance uses the immutable source of this turn. An unrelated
    # direct note must get its own turn, not a .done in a different room. A
    # focused work alarm similarly has an existing addressed task to finish.
    scoped = _cases_enabled() and (
        bool(work_id and getattr(current, 'work_alarm_id', ''))
        or (getattr(current, 'kind', '') == 'chat_turn' and transport.is_room(room)))
    import turn_inbox
    drain_start = time.monotonic()
    acknowledgements = []
    additions, ack = turn_inbox.collect(sys.modules[__name__], current, messages)
    acknowledgements.append(ack)
    if current is not None and room != STREAM:
        direct, direct_ack = turn_inbox.collect(
            sys.modules[__name__], current, messages,
            source_room=STREAM, owner_direct=True, bound_only=scoped)
        additions.extend(direct)
        acknowledgements.append(direct_ack)
    if (current is not None and _bot is not None
            and botapi.is_telegram_key(str(current.delivery_chat_id or ''))):
        telegram, telegram_ack = telegram_inputs.collect(sys.modules[__name__], current, messages)
        additions.extend(telegram)
        acknowledgements.append(telegram_ack)
    owner_room = str(getattr(_bot, "owner_id", "") or "")
    if current is not None and owner_room and room != owner_room:
        direct, direct_ack = telegram_inputs.collect(
            sys.modules[__name__], current, messages,
            source_room=owner_room, owner_direct=True, bound_only=scoped)
        additions.extend(direct)
        acknowledgements.append(direct_ack)
    initial = _INITIAL_FILES.get()
    if current is not None and initial and str(current.delivery_chat_id) == initial["room"]:
        prefix = "[Файлы сообщения владельца; " + initial["source_id"] + "]\n"
        if not any(isinstance(m.get("content"), str) and m["content"].startswith(prefix)
                   for m in messages):
            lines = _batch_files(initial["paths"], run_id=current.run_id)
            if lines:
                additions.insert(0, {"role": "user", "content": prefix + "\n".join(lines)})

    if additions:
        log.info("turn late_inputs=%d collect_ms=%.2f", len(additions), (time.monotonic()-drain_start)*1000)

    def acknowledge():
        for call in acknowledgements:
            call()

    return additions, acknowledge


@_frame_pinned
def _batch_images(text: str, paths: list[str], *, room: str, source_id: str,
                  run_id: str) -> tuple[str | list[dict], str]:
    """Use normal image admission/rendering, then make every pixel durable.

    Keep inbox files until the ordinary sweeper: a crash before checkpoint must
    be replayable from source, without trusting a derived binding sidecar.
    """
    refs, notes = _ingest_attachments(paths, chat_id=room, message_id=source_id, move=False)
    caption = (text + ('\n' + '\n'.join(notes) if notes else '')).strip()
    if not refs:
        return caption, caption
    # `_media_prompt` показывает последние max_turn_media и молча режет первые —
    # для владельца это должно быть словами в той же реплике, а не тишиной.
    try:
        limit = _agent._media_spool().max_turn_media
    except Exception:
        limit = None
    if limit is not None and len(refs) > limit:
        dropped = ', '.join(Path(r.path).name for r in refs[:-limit])
        caption = (caption + '\n' + _frame_word('native.runner._batch_images.621', '[вложений больше лимита хода: {p0} > {p1}; показаны последние {p2}, не показаны: {p3}]', p0=f'{len(refs)}', p1=f'{limit}', p2=f'{limit}', p3=f'{dropped}')).strip()
    ctx = _agent.ChannelContext(chat_id=room, is_dm=True, owner=True, known=True)
    _augmented, content = _agent._media_prompt(caption, tuple(refs), ctx)
    if not run_id:
        raise RuntimeError(_frame_word('native.runner._batch_images.626', 'active image intake requires a durable run'))
    archived = _agent._archive_run_media(run_id, refs, prefix='inbox', strict=True)
    if isinstance(content, list):
        for block in content:
            if block.get('type') == 'image':
                replacement = archived.get(str(block.get('path') or ''))
                if replacement is None:
                    raise RuntimeError(_frame_word('native.runner._batch_images.633', 'active image was not archived'))
                block['path'] = str(replacement)
    # Future text history can locate the exact durable media, without pretending
    # it contains pixels. The current model input carries the image blocks.
    locators = [_frame_word('native.runner._batch_images.637', '[изображение: {p0}]', p0=f'{path}') for path in archived.values()]
    archive = (caption + '\n' + '\n'.join(locators)).strip()
    return content, archive


@_frame_pinned
def _orient(chat_id: str) -> str:
    bits = [_frame_word('native.runner.window_orient', _WINDOW_ORIENT)] if transport.is_room(chat_id) else []
    if _ORIENT_EXTRA:
        bits.append(_ORIENT_EXTRA() if callable(_ORIENT_EXTRA) else _ORIENT_EXTRA)
    # Addressing knows the authenticated handle; the voice must know it too.
    # Read the active transport on every turn rather than teaching a nickname
    # through authored memory or changing the agent's name/constitution.
    if _bot is not None:
        try:
            identity = getattr(_bot, "identity_line", None)
            line = identity() if callable(identity) else ""
            if isinstance(line, str) and line:
                bits.append(line)
            cooldown = getattr(_bot, "cooldown_snapshot", None)
            if callable(cooldown):
                bits.append(_frame_word('native.runner._orient.657', 'Telegram send constraint (not voluntary cadence): ') + json.dumps(cooldown(chat_id), ensure_ascii=False))
            status = getattr(_bot, "status_line", None)
            if callable(status):
                bits.append(status())
            proxy=getattr(_bot,'proxy_line',None)
            if callable(proxy): bits.append(proxy())
        except Exception:
            log.debug("профиль Telegram не вошёл в контекст", exc_info=True)
    elif _install_root is not None:
        try:
            import telegram_proxy
            config=json.loads(boot.read_config_text(_install_root/'helene.json'))
            proxy=(config.get('telegram') or {}).get('proxy') or {}
            if proxy.get('enabled'):
                bits.append(_frame_word('native.runner._orient.671', 'Telegram: выбран серверный прокси {p0}, но транспорт не запущен; связь не подтверждена. Настройка — telegram.proxy в helene.json, карточка Telegram → Telegram через сервер. Ключ прокси секретный, в сообщения его не выводить.', p0=f"{telegram_proxy.public_address(str(proxy.get('url') or ''))}"))
        except (OSError,ValueError,TypeError):
            pass
    # 1.2.5: на чём агент работает сейчас и кто менял последним — в каждом ходе. Без этого
    # модель узнавалась рукой из снимка раннера, а смена владельцем читалась «обновлением».
    try:
        import brain_trail
        line = brain_trail.orient_line(_tree) if _tree is not None else ""
        if line:
            bits.append(line)
    except Exception:
        log.debug("строка мозга в кадр не собралась", exc_info=True)
    # Расширения владельца (25.09, K): что подключено и что не загрузилось и почему —
    # агент видит выключенное расширение как строку, а не как исчезновение тула.
    try:
        import extensions
        line = extensions.state_line()
        if line:
            bits.append(line)
    except Exception:
        pass
    return " ".join(bits)


def _read_passport(home: Path) -> str:
    """Версия программы из паспорта поставки (`helene-build.json` в корне) или ''."""
    try:
        data = json.loads((Path(home) / "helene-build.json").read_text(encoding="utf-8-sig"))
        return str(data.get("version") or "")
    except Exception:
        return ""


def _run_turn(chat_id: str, convo: str, speaker: str, ctx, media_refs: tuple = (),
              priority_note: str = "", *, package_update: str = '',
              dm_frame: dict | None = None) -> "object | None":
    """Один её ход с уже собранным контекстом. -> envelope или None (упал).

    `media_refs` — картинки из окна (0.5.0); без них вызов дерева тот же, что и
    раньше (аргумент не передаётся вовсе — стенды с заглушкой дерева его не знают).
    """
    # КЕАТ (1.0.0): расписки захвата ленты — только личному потоку владельца и только
    # когда захват поднят; остальным ходам сайдкар не нужен, дерево его не ждёт.
    turn_start = time.monotonic()
    keat_stream = (os.environ.get("PRAXIS_KEAT_CAPTURE") == "on"
                   and bool(getattr(ctx, "is_dm", False)) and bool(getattr(ctx, "owner", False)))
    sidecar: dict | None = {} if keat_stream else None
    continuation_api = getattr(_agent, 'frame_continuation', None)
    source = {}
    tape = None
    if dm_frame is None:
        dm_frame = {}
    refresh = lambda: _continuation_snapshot(chat_id)
    continuation_enabled = os.getenv('PRAXIS_FRAME_CONTINUATION', 'on') == 'on'
    from localharness import group_tape
    if package_update:
        # A deferred inspection is addressed by its installation receipt. Do
        # not rebind it to FIRST or to an unrelated turn since the update.
        history, current = [], convo
    elif group_tape.active(_agent, _life, _bot, chat_id, getattr(ctx, 'is_dm', True)):
        group_source = getattr(ctx, 'telegram_group_source', '')
        try:
            tape, observed, media = _group_source(chat_id, bool(group_source))
            if group_source and group_source != 'botapi:' + tape['botapi_account']:
                raise ValueError('telegram_group_account_changed')
            observed = group_tape.speech(tape, observed, ctx)
            history, current = continuation_api.dialogue(observed['rows'], exact=True)
            convo = '\n'.join(row['line'] for row in observed['rows'])
            if not convo.strip():
                raise ValueError('telegram_group_tape_empty')
            refs, notes = _telegram_media_refs(chat_id, ctx,
                admitted=_selected_media(chat_id, observed['rows'], media))
            media_refs = tuple(media_refs) + tuple(refs)
            if current.strip() and continuation_enabled and not media_refs and not notes:
                source = observed
                def refresh():
                    fresh, snapshot, _ = _group_source(chat_id, bool(group_source))
                    return group_tape.speech(fresh, snapshot, ctx)
            # Last speaker may be the agent, e.g. an input admitted during
            # delivery. In that case the role renderer requires a flat tape.
            current = current or convo
            if notes:
                suffix = '\n\n' + '\n'.join(notes)
                convo += suffix
                current += suffix
        except Exception:
            # Never substitute an unrelated room, a stale FIRST, or the raw
            # archive tail on a failed read. No activation/ACK has run yet.
            log.exception('Telegram group tape unavailable [%s]', chat_id)
            return None
    elif _dialogue_store() is not None:
        # SQL is authoritative even when FIRST is off, the turn has an image,
        # or there is not yet a previous answer. A raw mirror tail can include
        # covered messages; use the same selected rows for grounding and roles.
        projected = []
        eligible = continuation_api is not None and continuation_enabled and not media_refs and not keat_stream
        history, current = _dialogue(chat_id, sidecar, continuation=source if eligible else None,
                                     projection=projected, dm_frame=dm_frame)
        convo = '\n'.join(row['line'] for row in projected)
        if not convo.strip():
            log.warning('No admitted SQL input [%s]; refusing a flat mirror fallback', chat_id)
            return None
        if str(chat_id).isdecimal():
            archive = _bot.rooms.archive_rows(chat_id, _last_n(chat_id))
            refs, notes = _telegram_media_refs(chat_id, ctx,
                admitted=_selected_media(chat_id, projected, archive))
            media_refs = tuple(media_refs) + tuple(refs)
            if media_refs or notes:
                source.clear()
            if notes:
                suffix = '\n\n' + '\n'.join(notes)
                convo += suffix
                if current:
                    current += suffix
    elif continuation_api is not None and continuation_enabled and not media_refs and not keat_stream:
        history, current = _dialogue(chat_id, sidecar, continuation=source)
    else:
        history, current = (_dialogue(chat_id, sidecar) if sidecar is not None
                            else _dialogue(chat_id))
    orient = _orient(chat_id)
    previews = []
    # 03.12.2026 (слово владельца): где этот ход стоит в комнате. Ход в теме форума открывается
    # ориентиром — комната, её темы и последние реплики соседних тем, — как у живого Праксис.
    # Личка, окно и группа без тем ориентира не имеют: рядом нет других мест. Рычаг владельца:
    # PRAXIS_ROOM_ORIENTATION=off в helene.json (`env`) снимает его.
    if not getattr(ctx, 'is_dm', True) and _tree is not None:
        try:
            import room_orientation
            rooms = getattr(_bot, 'rooms', None)
            if rooms is not None:
                # Read siblings under the same archive gate as the selected
                # tape; never take a bot identity from a neighbour's own row.
                with rooms._record_lock:
                    account = tape['botapi_account'] if tape is not None else rooms.account
                    if not account or rooms.account != account or str(rooms.owner_id) != str(_bot.owner_id):
                        raise ValueError('telegram_orientation_account_changed')
                    place = room_orientation.bundle(_tree, chat_id, account=account,
                        owner_id=str(rooms.owner_id), previews=previews)
            else:
                place = room_orientation.bundle(_tree, chat_id)
            if place:
                orient = place + ("\n\n" + orient if orient else "")
        except Exception:
            log.debug("ориентир по комнате не собрался [%s]", chat_id, exc_info=True)
    if getattr(ctx, 'owner', False) and getattr(ctx, 'is_dm', False):
        import owner_context
        companion = owner_context.companion(_life, chat_id,
            telegram_rooms=getattr(globals().get('_bot'), 'rooms', None), proof=dm_frame)
        if companion:
            orient += '\n\n' + companion
    if getattr(ctx, "owner", False) and getattr(ctx, "is_dm", False) and _tree is not None:
        # Distribution text is a candidate, never persona. Only the owner's
        # addressed turn shows this pointer to the starter kit. The skill catalog
        # itself is another matter: since 03.12.2026 (the owner's word) it stands in
        # the persona of every turn, any audience — see `self_map`.
        import kit_proposals
        proposal_note = kit_proposals.pending_line(
            _tree, _install_root / "kit-birth.json" if _install_root is not None else None)
        if proposal_note:
            orient = proposal_note + "\n\n" + orient
    extra = {"media_refs": tuple(media_refs)} if media_refs else {}
    if sidecar:
        extra["occurrence_sidecar"] = sidecar
    # 25.09 (G): ход в этом чате начался — его уведомления из накопителя сняты (агент
    # видит всю комнату сам). Слова о других комнатах остаются до их ходов.
    try:
        from core import notices as core_notices
        core_notices.clear_chat(chat_id)
    except Exception:
        log.debug("накопитель уведомлений: снятие для [%s] не удалось", chat_id, exc_info=True)
    _ext_hook("before_turn", chat_id)
    envelope = None
    try:
        # 27.09: «ход начал владелец своими словами» — для руки update_request, которая
        # передаёт его «да» исполнителю обновлений. Служебные ходы (рождение, будильник,
        # отчёт об обновлении) тоже идут с owner=True в окне, но их повод пишет «Hélène».
        _owner_words[0] = bool(getattr(ctx, "owner", False)) and speaker != updates.SYSTEM_SPEAKER
        # 07.10 (агент): приоритетный баннер встаёт ПЕРВОЙ строкой orient —
        # кадр открывается «сработал приоритет, требуется действие».
        turn_orient = orient
        if getattr(_agent, '_application_speech', None) is not None:
            from localharness.speech_bridge import turn_note
            turn_orient = turn_note(_agent) + '\n\n' + str(turn_orient or '')
        if priority_note:
            turn_orient = str(priority_note) + "\n\n" + str(turn_orient or "")
        from contextlib import nullcontext
        continuation_gap = ('package_update' if package_update else
                            'media_adapter_not_qualified' if media_refs else
                            'keat_adapter' if keat_stream or tape is None and os.getenv('PRAXIS_KEAT') == 'serve' else
                            'disabled' if not continuation_enabled else
                            'canonical_source_unavailable' if not source else '')
        source_binding = (continuation_api.bind_source(source, refresh, reason=continuation_gap)
                          if continuation_api is not None else nullcontext())
        from contextlib import ExitStack
        with ExitStack() as admission:
            admission.enter_context(source_binding)
            if package_update:
                import update_inspection
                admission.enter_context(update_inspection.package_turn(ctx, package_update))
            if tape is not None:
                admission.enter_context(_agent.frame_epoch.bind(chat_id, None, tape=tape))
                admission.enter_context(group_tape.first_request(_agent, _bot.rooms, tape, previews=previews))
            elif dm_frame:
                admission.enter_context(group_tape.first_request(_agent, _bot.rooms, dm_frame))
            observations = getattr(_agent, 'addressed_replies', None)
            if observations is not None and _tree is not None:
                admission.enter_context(observations.bind(_tree, chat_id))
            log.info("turn prepare_ms=%.2f", (time.monotonic()-turn_start)*1000)
            envelope = _agent.voice_turn_envelope(
                chat_id, convo, speaker, ctx=ctx, history=history, current_text=current,
                orient=turn_orient, **extra)
        return envelope
    except Exception:
        log.exception("ход упал в дереве [%s]", chat_id)
        return None
    finally:
        _owner_words[0] = False
        log.info("turn envelope_ms=%.2f", (time.monotonic()-turn_start)*1000)
        _ext_hook("after_turn", chat_id, envelope)


def _note_incoming(*, chat_id: str, text: str, sender: str, sender_id: str, is_dm: bool,
                   title: str = "", message_id: str = "", ts: float | None = None) -> None:
    """Входящее из Telegram — в накопитель уведомлений дерева (25.09, G).

    Зовётся из потока приёма бота/аккаунта до хода: пока идёт ход в другом чате, строка
    покажется агенту в ближайшем вводе модели (изменчивый хвост кадра и итерации
    тул-цикла), а ход этого чата снимет её сам (`clear_chat` в `_run_turn`). В издании
    окон-долгожителей нет, поэтому `owner_line` не пишется: реплика владельца в ЛС и так
    едет событием комнаты, с содержимым — аудитория владельческая.
    """
    try:
        from core import notices as core_notices
    except Exception:
        return
    try:
        core_notices.note_incoming(
            kind="dm" if is_dm else "mention", chat_id=str(chat_id),
            chat_title=str(title or sender or ""), who=str(sender or ""),
            message_id=str(message_id or ""), gist=str(text or ""), private=bool(is_dm),
            ts=ts, is_owner_dm=False)
    except Exception:
        log.debug("накопитель уведомлений: запись [%s] не легла", chat_id, exc_info=True)


def _ext_hook(event: str, *args) -> None:
    """Крючки расширений владельца (25.09, K): сбой — в журнал, ход не рвётся."""
    try:
        import extensions
        extensions.run_hook(event, *args)
    except Exception:
        log.debug("крючки расширений (%s) не отработали", event, exc_info=True)


def _compact(chat_id: str) -> None:
    """Обновить предложение авторского компакта. Не вызывает модель и не сворачивает за агента."""
    if _life is None:
        return
    try:
        result = _life.compact_if_due(chat_id)
    except Exception:
        log.warning("свёртка горячего слоя не прошла [%s]", chat_id, exc_info=True)
        return
    finally:
        if _refresh_care is not None:
            _refresh_care.request(chat_id)
    folded = int((result or {}).get("folded") or 0)
    if folded:
        log.info("свёртка [%s]: свёрнуто %d записей", chat_id, folded)


def _close_run(envelope, chat_id: str, *, delivered_text: str = "",
               spoken_by_hand: int = 0, media_count: int = 0,
               declared_silence: bool = False, intent_prepared: bool = False) -> None:
    """Закрыть durable-прогон так, как это делает живой раннер на границе.

    Без этого карточка хода вечно оставалась `running`, и КАЖДЫЙ старт руннера
    «восстанавливал» вчерашний успешный ход в paused. Ровно те же вызовы, что у
    mtproto: доставили текст мы — started → text_accepted → finalize; текста на
    границе нет (рука уже сказала, или она промолчала) — completed(silent=True),
    редьюсер сам сведёт расписки. deferred/failed не трогаем: их состояние
    принадлежит durable-механике и закрывается её путями.
    """
    run_id = str(getattr(envelope, "run_id", "") or "")
    if not run_id or getattr(envelope, "deferred", False) \
            or getattr(envelope, "failed", False):
        return
    try:
        if delivered_text:
            if not intent_prepared and not getattr(envelope, 'outbound', ()):
                _agent.run_delivery_started(run_id, chat_id=chat_id,
                                            text_chars=len(delivered_text),
                                            media_count=int(media_count))
            _agent.run_delivery_text_accepted(run_id, text=delivered_text)
            _agent.run_delivery_finalize_recovered(run_id)
        elif getattr(envelope, 'outbound', ()):
            # A file already owns the intent. Never replace a failed handoff
            # with a zero-effect silence receipt, even if enqueue failed.
            return
        else:
            # Silence is a decision only when stay_silent declared it. Text written without
            # reply is an internal note: the receipt must not call that a chosen silence.
            if spoken_by_hand:
                reason = (f"reply hand delivered {spoken_by_hand} message(s); "
                          "boundary carries no text")
            elif declared_silence:
                reason = "agent chose silence"
            else:
                reason = "turn ended without a reply hand (not a declared silence)"
            _agent.run_delivery_completed(run_id, silent=True,
                                          silent_reason=reason)
    except Exception:
        log.exception("запуск не закрылся расписками [%s]", run_id)


def deliver_one_media(item, chat_id: str, *, authorize, reconcile_only=False) -> str:
    """Return the transport ID, not a human-readable caption. No route fallback."""
    from media_delivery import Held
    target = str(item.target_chat_id)
    if not item.queue_id or not target or target != str(chat_id):
        raise Held('authority')
    key = 'media:' + item.queue_id
    if not transport.is_room(target):
        bot = _bot
        if bot is None or not botapi.is_telegram_key(target):
            raise Held('channel_unavailable')
        return bot.deliver_file(
            Path(item.path), chat_id=target, caption=item.caption, media_kind=item.kind,
            voice_note=item.voice_note, delivery_key=key, receipt_id=True,
            authorize=authorize, reconcile_only=reconcile_only)
    room = _room(target)
    if room is None or room.stream != target:
        raise Held('channel_unavailable')
    relative = Path(item.path).resolve().relative_to(room.tree.resolve()).as_posix()
    return room.deliver_once(item.caption, key=key, media_path=relative,
                             media_kind='image' if item.kind == 'photo' else item.kind,
                             authorize=authorize, reconcile_only=reconcile_only)


def deliver_speech(job, audio, check) -> str:
    """Complete an admitted voice request without reopening its model turn."""
    target = job['chat_id']
    check()
    if _bot is not None and target != STREAM and botapi.is_telegram_key(target):
        result = _bot.deliver_file(audio.path, chat_id=target, caption=job['caption'],
                                   media_kind='audio', voice_note=True)
        refusal = getattr(_agent, 'DirectSendRefusal', ())
        if refusal and isinstance(result, refusal):
            raise RuntimeError('Speech delivery refused')
        return str(result)
    if not transport.is_room(target):
        raise RuntimeError('Speech recipient transport is unavailable')
    from deskd import artifacts
    room = _room(target)
    if room is None or room.stream != target:
        raise RuntimeError('Speech recipient room is unavailable')
    relative = artifacts.stage(room.tree, audio.path)
    check()
    message_id = room.deliver_once(job['caption'], key='speech:' + job['id'],
                                   media_path=relative, media_kind='audio', authorize=check,
                                   strict_archive=bool(job.get('recovered_at')))
    return 'window:' + str(message_id)


def speech_failed(job, status):
    """A product notice, never an instruction asking the agent to inspect audio."""
    log.warning('Speech request %s ended as %s', job['id'], status)
    if transport.is_room(job['chat_id']):
        product_notices.deliver(_room(job['chat_id']), ('speech_unknown' if status=='unknown' else 'speech_failed') ,kind='speech', source_id='speech-error:' + job['id'])


def _stage_outbound(envelope, chat_id: str, *, intent_prepared=False, boundary_text='') -> list:
    """Stage the exact batch before crossing a transport boundary."""
    items = list(getattr(envelope, 'outbound', ()) or ())
    if not items:
        return []
    run_id = str(getattr(envelope, 'run_id', '') or '')
    queue_ids = [str(getattr(item, 'queue_id', '') or '') for item in items]
    if not run_id or not all(queue_ids) or len(set(queue_ids)) != len(items):
        log.error('Missing or ambiguous media intent [%s]', run_id)
        return []
    try:
        if not intent_prepared and not getattr(envelope, 'deferred', False) and not getattr(envelope, 'failed', False):
            text_plan = None
            if boundary_text and transport.is_room(chat_id):
                text_plan = dict(schema=_agent._TELEGRAM_TEXT_PLAN_SCHEMA,
                                 conversation_id=chat_id, peer_id=chat_id, topic_id=None,
                                 chunks=[dict(index=0, text=boundary_text,
                                              delivery_key=f'run:{run_id}:chunk:0')])
            _agent.run_delivery_started(run_id, chat_id=chat_id, text_chars=len(boundary_text),
                                        text_plan=text_plan, media_count=len(items), media_queue_ids=queue_ids)
        spool = _agent._media_spool()
        for item in items:
            try:
                spool.enqueue(item)
            except Exception:
                # A replay can have an existing item. Compare the actual durable
                # descriptor, not only its queue id, before using those bytes.
                log.warning('Media enqueue failed [%s]', item.queue_id, exc_info=True)
        staged = {item.queue_id: item for item in spool.pending()}
        return [item for item in items if staged.get(item.queue_id) == item]
    except Exception:
        log.exception('Media staging failed [%s]', run_id)
        return []


def _deliver_outbound(envelope, chat_id: str, *, intent_prepared=False, boundary_text='', staged=None) -> int:
    import media_delivery
    pending = (staged if staged is not None else _stage_outbound(
        envelope, chat_id, intent_prepared=intent_prepared, boundary_text=boundary_text))
    if not pending:
        return 0
    run_id = str(envelope.run_id)
    try:
        adapter = _agent._helene_continuity
        return media_delivery.deliver(adapter, run_id, str(chat_id), pending,
                                      deliver_one_media, log, live=True,
                                      accepted=lambda item, mid: _ext_hook('on_delivery', chat_id, item, mid))
    except Exception:
        log.exception('Media batch retained [%s]', run_id)
        return 0


def _observe_case_input(room, ingress_id, text, attachments):
    if not (_continuity and _cases_enabled() and ingress_id.startswith('note:')):
        return
    import hashlib
    from localharness import case_dispatch
    documents = []
    for rel in attachments:
        if Path(rel).suffix.lower() in _IMAGE_EXT or _audio_attachment(rel):
            continue
        path = _audio_source(rel)
        if path is None:
            continue
        with path.open('rb') as handle:
            size = os.fstat(handle.fileno()).st_size
            digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        documents.append(dict(path=path.relative_to(_tree.resolve()).as_posix(), size=size, sha256=digest))
    case_dispatch.observe(_continuity, room, ingress_id, text, documents)


def handle_desk(message: str, room: str = STREAM, attachments: list[str] | tuple[str, ...] = (),
                 *, ingress_id: str = "", note_path: Path | None = None) -> None:
    """Одна записка из окна — один ход агента в комнате `room`.

    `attachments` — пути картинок из подвала записки (0.5.0): они уезжают в
    медиа-спул и кладутся в кадр рядом с текстом; в памяти комнаты реплика
    владельца получает строку `[изображение: имя]` на каждую, чтобы прожитое
    не расходилось с тем, что видела модель.

    `ingress_id` — СТАБИЛЬНАЯ идентичность входа: штамп имени записки из
    inbox (20.09). Раньше source_id рождался из «сейчас», и повтор записи
    после рестарта создавал другую identity — дубли в памяти и второй ход
    по тому же поводу. Память жизни дедуплицирует по
    `window:{source_id}:{direction}`, так что стабильный id делает replay
    идемпотентным: тот же повод — та же строка жизни, не новая.
    """
    now = _now()
    source_id = str(ingress_id or "").strip() or f"{room}-{int(now.timestamp() * 1000)}"
    desk = _room(room)
    enrolled = _dialogue_store() is not None
    if note_path is not None and (enrolled or _continuity is not None):
        phase = _note_phase(note_path)
        if phase not in ('', 'life', 'ready'):
            raise RuntimeError('Window turn already admitted')
        if not phase:
            _note_tries_bump(note_path.parent, note_path.name, 0, stage='life' if enrolled else 'ready')
    display_text = message
    write_start = time.monotonic()
    _archive_inputs(attachments,room,source_id,now)
    heard, remaining = _hear_attachments(list(attachments or ()))
    pictures = [path for path in remaining if Path(path).suffix.lower() in _IMAGE_EXT]
    files = [path for path in remaining if path not in pictures]
    refs, notes = _ingest_attachments(pictures, chat_id=room, message_id=source_id, move=False)
    labels = heard + [f"[изображение: {Path(r.path).name}]" for r in refs] + notes + [f"[файл: {Path(path).name}]" for path in files]
    if labels:
        message = (message + "\n" + "\n".join(labels)).strip()
    # Восприятие пишет память ДО кадра — как в живом раннере: кадр читает горячий
    # слой, и текущая реплика обязана быть в нём, иначе она отвечала бы на пустоту.
    if display_text.strip() or not attachments:
        desk.archive(display_text, outgoing=False, now=now, source_id=source_id)
    desk.life(message, direction="in", actor=_speaker, source_id=source_id, now=now,
              required=enrolled)
    _observe_case_input(room, source_id, display_text, files)
    log.info("turn window_ingest_ms=%.2f", (time.monotonic()-write_start)*1000)
    token = _INITIAL_FILES.set({"room": room, "source_id": source_id, "paths": files} if files else None)
    try:
        with contextlib.ExitStack() as stack:
            activation = None
            if _continuity is not None and source_id.startswith('note:'):
                stack.enter_context(_continuity.owner_note(room, source_id))
                if note_path is not None:
                    # The first marker precedes manager.create. The second
                    # precedes any model call and survives run retention.
                    tries = _note_tries(note_path.parent, note_path.name)
                    def bind(context, stage):
                        if context.kind != 'chat_turn' or context.delivery_chat_id != room:
                            raise ValueError('Window run target changed')
                        _note_tries_bump(note_path.parent, note_path.name, tries,
                                         stage=stage + ':' + context.run_id)
                    activation = stack.enter_context(_continuity.activation(
                        lambda run: bind(run, 'creating'), lambda run: bind(run, 'started')))
            outcome = _turn_in_window(source_id, speaker=_speaker, room=room, origin_text=message,
                                      media_refs=tuple(refs),
                                      **({'inbox_turn': True} if activation is not None else {}))
            if activation is not None:
                if not activation['run_id'] or _note_phase(note_path) != 'started:' + activation['run_id']:
                    raise RuntimeError('Window run not opened; retain input')
            elif enrolled and note_path is not None and outcome != 'failed':
                _note_tries_bump(note_path.parent, note_path.name, 0, stage='started')
    finally:
        _INITIAL_FILES.reset(token)


def _model_truncated_notice(current, value) -> None:
    run_id = str(current.run_id)
    attempt = str(value.get("attempt") or 0)
    limit = str(value.get("limit") or 0)
    text = str(value.get("text") or "")
    values = {
        "run": run_id, "attempt": attempt, "limit": limit,
        "chars": str(value.get("text_chars") or 0), "preview": text[:1000] or "—",
    }
    product_notices.deliver(
        _room(STREAM), "turn_cut_continue", **values,
        source_id=f"model-truncated:{run_id}:{attempt}")
    if _bot is not None and str(getattr(_bot, "owner_id", "") or ""):
        _bot.deliver_text(
            str(_bot.owner_id), product_notices.legacy(product_notices.recipe(
                "turn_cut_continue", **values)),
            run_id=run_id, delivery_key=f"model-truncated:{run_id}:{attempt}")


def _stopped_pause_kind(envelope) -> str:
    if str(getattr(envelope, "stop_status", "") or "") != "paused" or _agent is None:
        return ""
    run_id = str(getattr(envelope, "run_id", "") or "")
    if not run_id:
        return ""
    try:
        row = next((row for row in _agent._runs().iter_events(run_id, reverse=True)
                    if row.get("kind") == "status_changed"
                    and row.get("to_status") == "paused"), None)
        details = (row or {}).get("details") or {}
        return str(details.get("pause_kind") or "")
    except Exception:
        return ""


def stopped_notice(envelope) -> str:
    """Notice kind for a deferred run, from the durable status the core observed.

    Only a checkpoint (paused/blocked) waits for a confirmation. Before 2.8.2 every stop,
    including a max_tokens cut, said «ждёт подтверждения» and offered nothing to confirm.
    An envelope from an older core carries no status and keeps the old checkpoint words.
    """
    status = str(getattr(envelope, "stop_status", "") or "")
    reason = str(getattr(envelope, "stop_reason", "") or "")
    if "max_tokens" in reason:
        return "turn_cut"
    if _stopped_pause_kind(envelope) == "road_wait":
        return "road_wait"
    if status in ("", "paused", "blocked"):
        return "paused"
    if status == "in_doubt":
        return "run_in_doubt"
    if status == "failed":
        return "turn_failed"
    return "run_stopped"


def _turn_in_window(source_id: str, *, speaker: str, birth: bool = False,
                    room: str = STREAM, origin_text: str = "",
                    media_refs: tuple = (), trigger_kind: str = "", package_update: str = '',
                    inbox_turn: bool = False) -> str:
    """Ход в комнате окна по уже записанному в память входящему.

    `origin_text` — точный текст повода (записка владельца, текст будильника):
    он ложится в неизменяемый authority-снимок прогона и в кадр как «настоящая
    реплика» (recall по ней, а не по всей ленте). Без него читалка окна брала
    повод из журнала ходов, где `in` режется до 200 знаков, — карточка
    напоминания 08.09 показывала обрубок, раскрывать было нечего.

    -> исход хода: "spoken" (слово доехало), "silent" (её решение молчать),
    "deferred" (чекпойнт), "failed" (ход не состоялся). Исход НУЖЕН наверху:
    отметка рождения пишется только по факту состоявшегося хода, а раньше она
    писалась безусловно — и провалившийся первый ход навсегда лишал агента
    возможности представиться (born.json уже есть, рождение не повторится).

    `room` — комната окна (задача A §3): свой архив, свой горячий слой памяти
    (`_dialogue(room)`), своё имя в кадре; память жизни — общая.
    """
    desk = _room(room)
    actor = {'owner': True}
    if package_update:
        # The owner is the audience, never the author of this system event.
        actor = dict(owner=False, principal_id=_agent.PRAXIS_SELF_PRINCIPAL, _scope_override='owner')
        convo = f'{speaker}: {origin_text}'
    else:
        convo = '' if _dialogue_store() is not None else _conversation(desk.lines(_last_n(room)), room)
    ctx = _agent.ChannelContext(chat_id=room, is_dm=True, known=True, **actor,
                                addressed=True, title=desk.title,
                                origin_text=str(origin_text or ""))
    # Флаг ядру ставится ЗДЕСЬ, перед каждым ходом: при разборе конфига дерево ещё не
    # загружено (`_agent is None`), и выставленный там флаг молча пропадал — первая
    # проверка 08.09 показала прогон всё ещё с «without a reply hand».
    if hasattr(_agent, "BOUNDARY_DELIVERS_UNSPOKEN"):
        _agent.BOUNDARY_DELIVERS_UNSPOKEN = bool(_deliver_unspoken or birth)
    desk.sent.clear()
    started = time.time()
    _set_busy(True, chat_id=room, source_id=source_id)
    envelope = None
    try:
        envelope = _run_turn(room, convo, speaker, ctx, media_refs=media_refs,
                             package_update=package_update)
    finally:
        _set_busy(False, str(getattr(envelope, "run_id", "") or ""))
    if trigger_kind == "wake" and envelope is not None:
        try:
            run_trigger.record_wake(_tree, str(getattr(envelope, "run_id", "") or ""),
                                    room, source_id)
        except (OSError, ValueError):
            log.exception("повод пробуждения не записался [%s]", source_id)
    # With no configured model an empty envelope can precede run creation.
    # Do not consult a previous turn's words or post a new notice on each retry.
    if envelope is None or (inbox_turn and not getattr(envelope, 'run_id', '')):
        # A previous attempt can fail before reaching this point. Only the
        # archive can tell whether a notice for this input already exists.
        product_notices.deliver(desk, 'turn_incomplete', source_id=source_id)
        return "failed"
    import control_watch
    with control_watch.delivery(lambda: _agent._runs(), str(getattr(envelope, "run_id", "") or "")) as permitted:
        if not permitted:
            log.info("boundary suppressed by durable cancellation")
            return "failed"
        spoken = list(desk.sent)
        text = str(getattr(envelope, "text", "") or "").strip()
        run_id = str(getattr(envelope, "run_id", "") or "")
        ending, word = ("", "")
        unspoken_note = False
        if not spoken and not text:
            # Рука reply молчала и конверт пуст. Медиа этого НЕ отменяет: 06.09 ход
            # со снимком экрана отдал в окно один «[файл]», а весь отчёт остался в
            # заметке хода — прежнее условие `and not media_count` считало файл
            # словом. Читаем запись хода: там либо её слово (заметка), либо её
            # решение молчать, либо ничего.
            record = _turn_record(room)
            ending, word = boundary_word(record)
            # The model wrote text but did not send it with reply. It stays an internal
            # note (never published); the owner is told that it exists in the steps.
            unspoken_note = (str(record.get("held") or "") == "unspoken"
                             and bool(str(record.get("note") or "").strip()))
            if ending == WORD and (birth or _deliver_unspoken):
                # Слово написано текстом, а не рукой reply: под поднятым рычагом это
                # заметка себе, и до окна она не дошла бы. Продукт по умолчанию
                # доставляет её на границе (agent.deliver_unspoken в helene.json),
                # потому что слабые модели теряют так каждое третье слово; при
                # рождении — всегда.
                text = word
                log.info("%s: слово пришло заметкой хода — доставляю на границе",
                         "рождение" if birth else "ход")
        staged = (_stage_outbound(envelope, room, boundary_text='' if spoken else text)
                  if getattr(envelope, 'outbound', ()) else [])
        if getattr(envelope, "deferred", False):
            # Ход остановлен durable-статусом. Молчать об этом нельзя: окно выглядело бы
            # зависшим. Но «ждёт подтверждения» — только чекпойнт (paused/blocked); обрыв
            # max_tokens, неизвестный исход и отмена подтверждения не ждут (Тим, 2.7.2).
            notice = stopped_notice(envelope)
            product_notices.deliver(
                desk, notice, run=run_id,
                **({"reason": str(getattr(envelope, "stop_reason", "") or "")}
                   if notice == "road_wait" else {}), source_id=source_id)
        elif getattr(envelope, "failed", False):
            product_notices.deliver(desk, 'turn_failed', run=run_id ,source_id=source_id)
        elif not spoken and text:
            # Рычаг речи опущен (или ход закрылся текстом): реплика — возврат хода,
            # доставляем её мы. Под поднятым рычагом сюда не попадаем: слово ушло рукой.
            key = (f'run:{run_id}:chunk:0' if run_id and getattr(envelope, 'outbound', ())
                   else source_id)
            desk.deliver(text, source_id=key)
            observation = getattr(_agent, 'addressed_replies', None)
            if observation is not None:
                observation.safe_accepted(_tree, run_id, room, desk.last_delivery_id,
                                          delivery_key=desk.last_delivery_key)
            if staged:
                _agent.run_delivery_text_chunk_accepted(run_id, index=0, delivery_key=key,
                                                         message_id=desk.last_delivery_id)
        media_count = _deliver_outbound(envelope, room, staged=staged)
        _pending_media = len(getattr(envelope, 'outbound', ()) or ()) - media_count
        if _pending_media > 0:
            product_notices.deliver(desk, 'files_pending', count=_pending_media, run=run_id, source_id=source_id)
        if not spoken and not text and not getattr(envelope, 'deferred', False) and not getattr(envelope, 'failed', False):
            # Владелец обязан видеть либо слово, либо явную пометку — пустое окно
            # после долгого хода читается как поломка. Пометка — плашка продукта
            # (`system`, вид `silence`): окно её показывает серым, память агента её
            # не получает, авторство ей не приписывается.
            if ending == SILENCE:
                log.info("ход %s: молчание по её решению%s", run_id,
                         f" ({word})" if word else "")
                product_notices.deliver(desk, ('silence_reason' if word else 'silence'), **({'agent':_agent_name,'reason':word} if word else {'agent':_agent_name}) ,source_id=source_id, kind='silence')
            elif not birth and not (getattr(_agent, '_application_speech', None)
                    and _agent._application_speech.accepted_for_run(run_id)):
                # При рождении плашку кладёт _maybe_birth — со своими словами.
                log.info("ход %s: закрыт без слова для окна%s", run_id,
                         " (только файл)" if media_count else "")
                product_notices.deliver(desk, ('closed_file' if media_count else
                                               'closed_unspoken' if unspoken_note else 'closed'),
                                        source_id=source_id, kind='silence')
        if not getattr(envelope, 'outbound', ()):
            _close_run(envelope, room,
                       delivered_text=(text if not spoken else ""),
                       spoken_by_hand=len(spoken), media_count=media_count,
                       declared_silence=(ending == SILENCE))
    log.info("ход %s [окно%s]: %.1f с, реплик рукой %d%s", run_id or "—",
             "" if room == STREAM else f" {room}", time.time() - started, len(spoken),
             "" if not media_count else f", медиа {media_count}")
    _compact(room)
    if getattr(envelope, "deferred", False):
        return "deferred"
    if getattr(envelope, "failed", False):
        return "failed"
    return "spoken" if (spoken or text or media_count) else "silent"


def handle_owner_note(chat_id: str, message: str, attachments=(), *, ingress_id: str = '') -> None:
    """Реплика владельца ИЗ ОКНА в telegram-комнату (записка `__to__` композера).

    Окно — ещё одна дверь владельца в любую его комнату (слово владельца 31.08):
    реплика записывается его именем в память комнаты, ход идёт там же, ответ
    уезжает в Telegram. В Telegram сама реплика не отправляется — бот не имеет
    права говорить чужими словами, и расписки это отличие сохраняют (source
    события жизни = window, не botapi).
    """
    if _bot is None:
        log.warning("записка адресована «%s», а бота нет — некуда везти", chat_id)
        return
    now = _now()
    heard, _remaining = _hear_attachments(list(attachments or ()))
    if heard:
        message = (message+'\n'+'\n'.join(heard)).strip()
    _bot.rooms.describe(chat_id, title=_room_title(chat_id),
                        is_dm=bool(_bot.rooms.meta(chat_id).get("is_dm", True)),
                        sender=(_speaker, _bot.owner_id))
    import mimetypes
    from deskd import artifacts
    staged=[]
    inbox=(Path(_tree)/'memory/.control/desk_inbox').resolve() if _tree is not None else None
    for rel in attachments or ():
        source=(inbox/rel).resolve() if inbox is not None else None
        if source is None or inbox not in source.parents or not source.is_file(): raise ValueError('Вложение не найдено в записке владельца.')
        path=artifacts.stage(_tree,source)
        suffix=source.suffix.lower()
        kind='image' if suffix in _IMAGE_EXT else 'audio' if _audio_attachment(rel) else 'file'
        payload={'media_path':path,'media_kind':kind,'media_name':artifacts.display_name(source),
                 'media_size':source.stat().st_size,'media_mime':mimetypes.guess_type(str(source))[0] or 'application/octet-stream'}
        if kind=='image':payload['media_preview_path']=path
        staged.append(payload)
    source_id=str(ingress_id or f"desk-{int(now.timestamp()*1000)}")
    for index,payload in enumerate(staged or [{}]):
        text=message if index==0 else ''
        if payload: text=(text+'\n'+f"[Вложение владельца: {payload['media_name']}; файл: {payload['media_path']}]").strip()
        _bot.rooms.record(chat_id,text,outgoing=False,sender=_speaker,source_id=source_id+f'-{index}',
            ts=now.timestamp(),source='window',sender_id=str(_bot.owner_id or ''),media=payload)
    handle_bot(chat_id, sender_override=(_speaker, str(_bot.owner_id or '')))


def _room_title(chat_id: str) -> str:
    """Имя комнаты, переживающее рестарт: карта в RAM → контакт-бук бота (диск).

    Без этого личка после перезапуска руннера звалась числом id — в заголовке,
    панели и записи хода, — пока Telegram не приносил новое сообщение.
    """
    known = str(_bot.rooms.meta(chat_id).get("title") or "")
    if known:
        return known
    peer = botapi.peer_thread(chat_id)[0]
    label = _bot.contacts.label(peer)
    return label if label != peer else ""


# One working copy per received file and process: every turn re-reads the same tail.
_DOCUMENT_COPIES: dict = {}


def _telegram_document(row) -> bool:
    """A Telegram document: stored as kind "file", or still waiting for its bytes."""
    if row.get('source')=='window':
        return False
    if row.get('media_kind'):
        return row.get('media_kind')=='file'
    return isinstance((row.get('media_source') or {}).get('document'),dict)


def _telegram_document_note(row, chat_id, scope, spool, owned) -> str:
    """A received Telegram document as the turn sees it: path, size and SHA, or why not.

    16.11 (AbstractDL): Praxis sent the agent a ZIP three times. The bytes were in
    memory/telegram-media/<hash>.bin, but the frame only said "no visual preview", with no
    path, so he searched the workspace and found an empty folder. Images already went into
    the scoped media spool (workspace/media/inbound/...); a document now goes there too,
    under its own name, and the note names the copy. Before the bytes arrive the note
    says so instead of sending the agent to search the disk.
    """
    sent=(row.get('media_source') or {}).get('document') or {}
    name=str(row.get('media_name') or (sent.get('file_name') if isinstance(sent,dict) else '')
             or _frame_word('native.runner.media.attachment', 'вложение'))
    message=str(row.get('source_message_id') or '?')
    stored=str(row.get('media_path') or '')
    if not stored:
        return _frame_word('native.runner.media.document_pending',
            '[Файл из Telegram: {p0}, сообщение {p1} — байтов пока нет: {p2} Не ищи его по диску: путь появится здесь, когда загрузка завершится.]',
            p0=name, p1=message, p2=str(row.get('media_error') or ''))
    try:
        source=(Path(_tree)/stored).resolve()
        if not owned(source,row) or not source.is_file():
            raise FileNotFoundError(stored)
        key=(str(chat_id),message,stored,source.stat().st_size)
        ref=_DOCUMENT_COPIES.get(key)
        if ref is None or not Path(ref.path).is_file():
            ref=spool.ingest_path(source,kind='document',chat_id=chat_id,
                message_id=str(row.get('source_message_id') or ''),scope=scope,filename=name,move=False)
            _DOCUMENT_COPIES[key]=ref
    except Exception as exc:
        return _frame_word('native.runner.media.document_failed',
            '[Файл из Telegram: {p0}, сообщение {p1}: байты получены, но рабочая копия не создалась ({p2}). Не описывай содержимое по догадке.]',
            p0=name, p1=message, p2=type(exc).__name__)
    return _frame_word('native.runner.media.document_ready',
        '[Файл из Telegram: {p0} от {p1}, сообщение {p2}; {p3} байт, SHA-256 {p4}. Рабочая копия: {p5}. Копия живёт около суток — для долгой работы перенеси её в свою папку.]',
        p0=name, p1=str(row.get('sender_name') or _frame_word('native.runner.media.person', 'Собеседник')),
        p2=message, p3=str(ref.size), p4=ref.sha256, p5=str(ref.path))


@_frame_pinned
def _telegram_media_refs(chat_id: str, ctx, *, admitted=None) -> tuple[list, list[str]]:
    if _tree is None: return [], []
    archive_root=(Path(_tree)/'memory/groups').resolve()
    archive=(archive_root/f'{chat_id}.jsonl').resolve()
    if archive.parent != archive_root or str(getattr(ctx,'chat_id',chat_id)) != str(chat_id):
        return [], []
    try:
        from jsonl_tail import tail_lines
        rooms = getattr(globals().get('_bot'), 'rooms', None)
        if (admitted is None and str(chat_id).isdecimal()
                and getattr(rooms, 'account', '') and hasattr(rooms, 'archive_rows')):
            admitted = [row for row in rooms.archive_rows(chat_id, _last_n(chat_id))
                        if not row.get('deleted')]
        rows = [] if admitted is None else admitted[-_last_n(chat_id):]
        if admitted is None:
            for line in tail_lines(archive, _last_n(chat_id)):
                try:
                    value=json.loads(line)
                except ValueError:
                    continue
                if isinstance(value,dict) and not value.get('deleted'):
                    rows.append(value)
        spool=_agent._media_spool()
    except Exception: return [], []
    # Use the same audience as _media_prompt validation: an owner in a group
    # still has a group audience, not the owner's private DM audience.
    scope=ctx.scope
    refs,notes=[],[]
    cap=max(0,int(getattr(spool,'max_turn_media',4)))
    # Reserve one slot per recent attachment, then spend spare slots on motion.
    eligible=[index for index,row in enumerate(rows) if row.get('media_preview_path') or
              row.get('media_kind') in ('animation','video') or
              str(row.get('media_path') or '').lower().endswith('.gif')]
    eligible=eligible[-cap:] if cap else []
    remaining=len(eligible)
    def owned(path: Path,row: dict):
        roots=[Path(_tree)/'memory/telegram-media']
        if row.get('source')=='window':roots.append(Path(_tree)/'media/artifacts')
        return any(root.resolve() in path.parents for root in roots)
    for index,row in enumerate(rows):
        if row.get('media_kind')=='audio' and row.get('media_path'):
            src=(Path(_tree)/row['media_path']).resolve()
            if not owned(src,row) or not src.is_file(): continue
            # Context assembly never starts historical ASR and never trusts the
            # old free-text error cache. Pending audio must not block new text.
            try:
                receipt=voice_admission.state(src)
                if receipt.get('status') != 'ready':
                    continue
                with src.open('rb') as stream:
                    digest=__import__('hashlib').file_digest(stream,'sha256').hexdigest()
                if receipt.get('sha256') != digest:
                    continue
            except (OSError, ValueError, TypeError):
                continue
            heard=_frame_word('native.runner.media.1436', '[Транскрипт голосового]: ')+str(receipt.get('transcript') or '')
            notes.append(_frame_word('native.runner.media.1437', '{p0} (голосовое, сообщение {p1}): {p2}', p0=f"{row.get('sender_name') or _frame_word('native.runner.media.person', 'Собеседник')}", p1=f"{row.get('source_message_id') or '?'}", p2=f'{heard}'))
            continue
        rel=row.get('media_preview_path')
        if _telegram_document(row):
            notes.append(_telegram_document_note(row,chat_id,scope,spool,owned))
            if not rel: continue
        if index not in eligible:
            if not rel and (row.get('media_path') or row.get('media_error')):
                notes.append(_frame_word('native.runner.media.1442', '[Медиа из Telegram: {p0}. Превью для зрения недоступно; не описывай содержимое по догадке.]', p0=f"{row.get('media_name') or _frame_word('native.runner.media.attachment', 'вложение')}"))
            continue
        remaining-=1
        # Index membership, not dict equality: identical archive rows still
        # consume separate reservations. Never allow a negative reservation to
        # increase the aggregate turn cap (including preview fallback).
        budget=max(0, min(cap-len(refs), cap-len(refs)-max(0,remaining)))
        if not budget:
            continue
        samples=[]
        motion=(row.get('media_kind') in ('animation','video') or
                row.get('media_mime')=='image/gif' or
                str(row.get('media_path') or '').lower().endswith('.gif'))
        if motion and row.get('media_path'):
            from telegram_media import vision_frames
            source=(Path(_tree)/str(row['media_path'])).resolve()
            if owned(source,row):
                samples=vision_frames(Path(_tree),source,max_frames=budget)
        sampled=bool(samples)
        if not samples and rel:
            path=(Path(_tree)/str(rel)).resolve()
            if owned(path,row) and path.is_file(): samples=[(path,None)]
        caption=_frame_word('native.runner.media.1464', '{p0}, сообщение {p1}: {p2}', p0=f"{row.get('sender_name') or _frame_word('native.runner.media.person', 'Собеседник')}", p1=f"{row.get('source_message_id') or '?'}", p2=f"{row.get('text') or ''}")
        samples=samples[:budget]
        for path,stamp in samples:
            if len(refs) >= cap:
                break
            try:
                refs.append(spool.ingest_path(path,kind='photo',chat_id=chat_id,
                    message_id=str(row.get('source_message_id') or ''),scope=scope,move=False,
                    caption=caption+(_frame_word('native.runner.media.1472', ' [кадр {p0} с]', p0=f'{stamp:.3f}') if stamp is not None else '')))
            except Exception:
                notes.append(_frame_word('native.runner.media.1474', '[Изображение из Telegram не удалось передать в зрение; не описывай его по догадке.]'))
        if sampled:
            notes.append(_frame_word('native.runner.media.1476', '[Медиа: {p0}; файл: {p1}. Выборочные кадры: ', p0=f"{row.get('media_name') or _frame_word('native.runner.media.animation', 'анимация')}", p1=f"{row.get('media_path')}")
                         + ', '.join(_frame_word('native.runner.media.1477', '{p0} с', p0=f'{stamp:.3f}') for _,stamp in samples)
                         + _frame_word('native.runner.media.1478', '. Это не все кадры; не додумывай движение между ними.]'))
        elif motion or row.get('media_kind')=='sticker_tgs':
            notes.append(_frame_word('native.runner.media.1480', '[Медиа: {p0}; файл: {p1}. ', p0=f"{row.get('media_name') or _frame_word('native.runner.media.animation', 'анимация')}", p1=f"{row.get('media_path')}")
                         + (_frame_word('native.runner.media.1481', 'Доступно только отдельное превью, не вся анимация.') if samples else
                            _frame_word('native.runner.media.1482', 'Кадры для зрения недоступны; не описывай содержимое по догадке.')) + ']')
    return refs,notes


def handle_bot(chat_id: str, *, sender_override=None, origin_text='', wake_source='') -> None:
    """Ход в бот-чате: сообщение уже в памяти (его записал поток приёма)."""
    pending_batch = []
    if sender_override is None:
        pending_batch = telegram_inputs.select(sys.modules[__name__], chat_id)
        if not pending_batch:
            return
        origin = pending_batch[0]["record"]
        queued_at = origin.get("created_at")
        if isinstance(queued_at, (int,float)):
            log.info("turn input_age_ms=%.2f", max(0, time.time()-queued_at)*1000)
        meta = {"is_dm": origin["is_dm"], "title": origin["title"]}
        sender_name = str(origin["row"].get("sender_name") or "?")
        sender_id = origin["sender_id"]
    else:
        # Explicit local owner notes retain their existing sealed ingress flow.
        meta = _bot.rooms.meta(chat_id)
        sender_name, sender_id = sender_override
    is_dm = bool(meta.get("is_dm", True))
    owner = bool(_bot.owner_id) and str(sender_id) == str(_bot.owner_id)
    if owner and is_dm and (pending_batch or (origin_text and not wake_source)):
        command_text = (pending_batch[0]["record"]["input_text"]
                        if pending_batch else origin_text)
        if _continue_failed_command(chat_id, command_text):
            if pending_batch:
                record = pending_batch[0]["record"]
                _bot.inputs.ack(
                    telegram_inputs.identity(record), record["nonce"], "")
            return
    # 07.10 (агент): фокус-окно. Приоритетная реплика (префикс) открывает
    # кадр секцией «ПРИОРИТЕТ — требуется действие»: в любом состоянии следующим
    # ходом агент видит, что сработал приоритет и что его просят сделать.
    # Гист зафиксирован в момент приёма (история хода несёт «Имя: текст» —
    # парсить её задним числом ненадёжно).
    group = False
    if not is_dm:
        from localharness import group_tape
        group = group_tape.active(_agent, _life, _bot, chat_id, is_dm)
        if not group and _dialogue_store() is not None:
            # Before getMe (or with a mismatched account) an unguarded SQL
            # tail is not a substitute for the edition's Telegram tape.
            log.warning('Telegram group has no verified account binding [%s]', chat_id)
            return
    projected = group or _dialogue_store() is not None
    dm_frame = None
    if not projected and is_dm and getattr(_bot.rooms, 'account', ''):
        # File mode (including rollback) reads the flat conversation and media
        # before _dialogue. A later cut could bless an already detached image
        # or fallback text after an edit. Keep this first cut through dispatch.
        from localharness import group_tape
        try:
            with group_tape.archive_guard(_bot.rooms, _bot.rooms.account, chat_id) as revisions:
                dm_frame = group_tape.direct_cut(_bot.rooms, chat_id, revisions)
        except (OSError, ValueError):
            log.exception('Telegram DM archive unavailable [%s]', chat_id)
            return
    convo = '' if projected else _conversation(_bot.rooms.lines(chat_id, _last_n(chat_id)), chat_id)
    if not projected and not convo.strip():
        return
    # ⚠ `principal_id` раньше не передавался вовсе, и кадр на КАЖДОМ ходе из
    # Telegram писал «личность транспортом НЕ подтверждена» — при том, что id
    # отправителя пришёл транспортом и досье вяжется именно по нему.
    # `known` тоже перестал быть константой: человек, которого владелец не
    # заводил, не «известный» (гейт входящих — в botapi._ingest).
    origin = (telegram_inputs.origin_fields(pending_batch[0]) if pending_batch
              else {'origin_text':origin_text})
    if group and pending_batch and pending_batch[0]['record'].get('telegram_group') is True:
        account = pending_batch[0]['record']['row'].get('telegram_account')
        if not account or account != _bot.rooms.account:
            return
        origin['telegram_group_source'] = 'botapi:' + account
    ctx = _agent.ChannelContext(chat_id=chat_id, is_dm=is_dm, owner=owner,
                                principal_id=str(sender_id or "") or None,
                                known=bool(owner or _bot.is_allowed(sender_id)),
                                addressed=True,
                                **origin,
                                title=_room_title(chat_id) or str(chat_id))
    _bot.sent_now.clear()
    import addressing as _addressing
    all_priorities = _bot.take_priorities(chat_id)
    selected = {telegram_inputs.identity(item['record']) for item in pending_batch}
    priorities = [row for row in all_priorities if row['id'] in selected
                  and str(row.get('sender_id') or '') == str(sender_id)]
    _bot.restore_priorities(chat_id, [row for row in all_priorities
                            if row['id'] not in selected and _bot.inputs.get(row['id'])])
    priority_note = '\n'.join(_addressing.priority_banner(row['sender'], row['gist']) for row in priorities)
    media_refs,media_notes=([],[]) if projected else _telegram_media_refs(chat_id,ctx)
    if media_notes: convo+='\n'+'\n'.join(media_notes)
    started = time.time()
    _set_busy(True, chat_id=chat_id)
    # 25.09 (F): видно, что агент думает, — «печатает…» всё время хода (раньше один
    # sendChatAction на весь ход гас через ~5 с), а по желанию владельца
    # (telegram.status_message) у долгого хода — пост «думаю (ЧЧ:ММ)…».
    import turn_pulse
    pulse = turn_pulse.TurnPulse(_bot, chat_id, typing=True,
                                 status=bool(_status_message))
    failed = ""
    envelope = None
    try:
        pulse.start()
        activation = (telegram_inputs.activation(sys.modules[__name__], pending_batch)
                      if pending_batch else contextlib.nullcontext())
        with activation:
            envelope = _run_turn(chat_id, convo, sender_name, ctx,
                                 priority_note=priority_note, media_refs=tuple(media_refs), dm_frame=dm_frame)
        if envelope is None:
            failed = "ход не дошёл до конца"
    except BaseException as exc:
        failed = type(exc).__name__
        raise
    finally:
        if envelope is None:
            _bot.restore_priorities(chat_id, priorities)
        _set_busy(False)
        pulse.stop(failed=failed)
    if envelope is None:
        if is_dm and owner:
            try:
                _bot.deliver_text(chat_id, "⚠ ход не дошёл до конца — "
                                           "подробности в логе движка.")
            except Exception:
                log.exception("не доложила владельцу о падении хода")
        return
    if wake_source:
        run_trigger.record_wake(_tree,str(getattr(envelope,'run_id','') or ''),chat_id,wake_source)
    import control_watch
    with control_watch.delivery(lambda: _agent._runs(), str(getattr(envelope, "run_id", "") or "")) as permitted:
        if not permitted:
            log.info("boundary suppressed by durable cancellation")
            return
        spoken = [t for c, t in _bot.sent_now if c == str(chat_id)]
        text = str(getattr(envelope, "text", "") or "").strip()
        run_id = str(getattr(envelope, "run_id", "") or "")
        ending = None
        if not spoken and not text:
            ending, word = boundary_word(_turn_record(chat_id))
            if ending == WORD and _deliver_unspoken:
                text = word
                log.info('Turn %s: delivering the terminal note at the Telegram boundary', run_id)
        plan = None
        import telegram_recovery
        if (not spoken and text and run_id and _continuity is not None
                and ((is_dm and owner) or (pending_batch and telegram_recovery.supports(pending_batch[0]['record'])))
                and not getattr(envelope,'deferred',False) and not getattr(envelope,'failed',False)):
            try:
                plan = _continuity.prepare_telegram_text(run_id,chat_id,text,
                    media_queue_ids=[str(item.queue_id) for item in (getattr(envelope,'outbound',()) or ())])
            except Exception:
                log.exception('Telegram result plan could not be saved [%s]',run_id)
                return
        # A local Window note in a Telegram group is not an incoming Telegram
        # post. Do not invent a resumable destination for it. It still uses
        # the same mutable group evidence: persist the intent and check that
        # exact model input BEFORE the first direct send, not on completion.
        direct_intent = False
        if _dialogue_store() is not None and not spoken and text and plan is None:
            if not run_id or getattr(envelope, 'deferred', False) or getattr(envelope, 'failed', False):
                return
            items = getattr(envelope, 'outbound', ()) or ()
            try:
                direct_intent = bool(_agent.run_delivery_started(
                    run_id, chat_id=chat_id, text_chars=len(text), media_count=len(items),
                    media_queue_ids=[str(item.queue_id) for item in items] or None))
            except Exception:
                log.exception('Telegram text not admitted [%s]', run_id)
                return
            if not direct_intent:
                return
        staged = (_stage_outbound(envelope, chat_id, intent_prepared=plan is not None or direct_intent,
                                  boundary_text='' if spoken else text)
                  if getattr(envelope, 'outbound', ()) else [])
        if plan is not None and not _continuity.deliver_telegram_plan(plan):
            return  # No upload while any part of the explanatory text is pending.
        media_count = _deliver_outbound(envelope, chat_id, staged=staged)
        _pending_media = len(getattr(envelope, "outbound", ()) or ()) - media_count
        if _pending_media > 0:
            # Unconfirmed includes permanent refusal and unknown outcomes.
            if is_dm and owner:
                try:
                    _bot.deliver_text(chat_id, product_notices.legacy(product_notices.recipe(
                        'files_pending', count=_pending_media, run=run_id)))
                except Exception:
                    log.exception("не доложила владельцу об очереди медиа [%s]", chat_id)
        if getattr(envelope, "deferred", False) or getattr(envelope, "failed", False):
            # Чужим людям внутренности не выкладываем — как в живом раннере: сбой
            # виден в карточке хода и логе, владельцу в личке — словами.
            deferred = getattr(envelope, "deferred", False)
            state = "приостановлен" if deferred else "не состоялся"
            log.warning("ход %s [бот %s]: %s", run_id or "—", chat_id, state)
            if is_dm and owner:
                try:
                    notice = stopped_notice(envelope)
                    _bot.deliver_text(chat_id, product_notices.legacy(product_notices.recipe(
                        notice, run=run_id,
                        **({"reason": str(getattr(envelope, "stop_reason", "") or "")}
                           if notice == "road_wait" else {}))) if deferred
                        else f"⚠ ход {state} (запуск {run_id}).")
                except Exception:
                    log.exception("не доложила владельцу о сбое хода")
        # Do not re-read a possibly different terminal note after admission.
        delivered_boundary = ""
        if not spoken and text and plan is None:
            try:
                receipt = _bot.deliver_text(chat_id, text, reply_evidence=True, run_id=run_id)
                if isinstance(receipt, _agent.DirectSendRefusal):
                    _agent.run_delivery_failed(run_id,str(receipt))
                    return
                delivered_boundary = text
            except Exception:
                log.exception("возврат хода не доставился [%s]", chat_id)
                _agent.run_delivery_blocked(run_id,reason='Telegram result was not delivered')
                return
        elif not spoken and not text and not media_count:
            if ending == SILENCE:
                log.info("ход %s [бот %s]: она промолчала (это её решение, не сбой)",
                         run_id, chat_id)
            else:
                log.info("ход %s [бот %s]: закрыт без реплики; явного решения молчать нет",
                         run_id, chat_id)
        if plan is None:
            _close_run(envelope, chat_id, delivered_text=delivered_boundary,
                       spoken_by_hand=len(spoken), media_count=media_count,
                       declared_silence=(ending == SILENCE), intent_prepared=direct_intent)
    log.info("ход %s [бот %s]: %.1f с, реплик рукой %d%s", run_id or "—", chat_id,
             time.time() - started, len(spoken),
             "" if not media_count else f", медиа {media_count}")
    _compact(chat_id)


def _write_anatomy(tree: Path, cfg: dict) -> None:
    """Снимок устройства для вкладки «Устройство» в окне — КОДОМ, не пересказом.

    Прозрачность — стержень продукта (слово владельца 31.08: «ясный список тулов,
    что они делают, чтение скиллов и их место, условие вызова, нутрянка
    простыми словами»). Полный набор берётся из сборщика catalog_tools_for
    ПОСЛЕ накладок издания. При режиме указателей offered_tools_for передаёт
    модели лишь прямые руки и describe/call; остальные доступны через call.
    Два списка различаются способом вызова, а не полномочиями.
    """
    try:
        ctx = _agent.ChannelContext(chat_id=STREAM, is_dm=True, owner=True,
                                    known=True, addressed=True, title=_title)
        offered = _agent.offered_tools_for(ctx)
        direct_names = {str(t.get("name") or "") for t in offered}
        # describe/call may exist only in the offered pointer manifest. Preserve
        # them as direct tools, without manufacturing them into the full catalog.
        catalog = _agent.catalog_tools_for(ctx)
        catalog_names = {str(t.get("name") or "") for t in catalog}
        rows = []
        for tool in [*catalog, *(t for t in offered
                                  if str(t.get("name") or "") not in catalog_names)]:
            schema = tool.get("input_schema") or {}
            name = str(tool.get("name") or f"[{tool.get('type') or 'hosted'}]")
            rows.append({
                "name": name,
                "desc": str(tool.get("description") or ""),
                "params": sorted((schema.get("properties") or {}).keys()),
                "required": list(schema.get("required") or ()),
                "invocation": "direct" if name in direct_names or bool(tool.get("type")) else "via_call",
            })
        skills_index = ""
        try:
            skills_index = (tree / "soul" / "skills" / "INDEX.md").read_text(
                encoding="utf-8")
        except OSError:
            pass
        telegram = dict(cfg.get("telegram") or {})
        import refresh_care
        anatomy = tree / "memory" / ".state" / "anatomy.json"
        _write_json(anatomy, {
            "written_at": _now().isoformat(timespec="seconds"),
            "agent_name": boot.agent_name(cfg),
            "owner_name": boot.owner_name(cfg),
            # ⚠ Здесь стоял список ИМЁН: `if k not in ("key", "api_key")`. Окно
            # завело рядом новое поле `model.keys` = {api, anthropic, chatgpt} —
            # фильтр его не знал, и все боевые ключи владельца поехали в этот
            # файл, то есть в GET /api/anatomy и на экран «Система». Перечисление
            # имён всегда проигрывает соседу, который заводит поле; `public_model`
            # чистит по имени И по форме значения, рекурсивно.
            "model": boot.public_model(cfg),
            # Запрос инженера установщика (доска, repair/setup.md): окно считало
            # мозг настроенным по одному лишь ИМЕНИ модели и рисовало «На связи»
            # над ходом, который упадёт без ключа. Ключ показывать нельзя, а факт
            # «ключ есть» и приговор самого дерева — можно и нужно.
            "has_key": bool(str((cfg.get("model") or {}).get("key")
                                or (cfg.get("model") or {}).get("api_key") or "").strip()),
            "brain_ready": _brain_ready(),
            # ⚠ Здесь стояло `boot.env_knobs(cfg)` — ручки среды ДОСЛОВНО, вместе
            # с тем, что владелец в них кладёт: OPENAI_API_KEY, токен бота, пароль
            # SMTP. Этот файл отдаётся по GET /api/anatomy, уезжает на телефон и
            # РИСУЕТСЯ ТАБЛИЦЕЙ на экране «Система» — то есть виден на скриншоте и
            # при демонстрации экрана. Строкой выше ключ из блока model вырезался,
            # а тут печатался: закрыта была ровно половина.
            "knobs": {**boot.safe_knobs(cfg, tree), **refresh_care.runtime_knobs(),
                      'PRAXIS_CONTINUITY': '1' if _cases_enabled() else '0'},
            "git": _git_state(tree),
            "transports": (["окно Hélène"]
                           + (["Telegram-аккаунт"] if str(telegram.get("mode") or "bot") == "account"
                              and telegram.get("api_id") else
                              ["Telegram-бот"] if telegram.get("bot_token") else [])),
            # Режим виден и владельцу (экран «Система»), и АГЕНТУ: анатомия —
            # его же снимок устройства. Знать, заперт ли он в своей папке и
            # доступны ли ему окна, он обязан из прибора, а не из догадки.
            "mode": modes.describe(_mode) if _mode else None,
            "sandbox": _sandbox_state(),
            # Тело руки `computer`: включено ли владельцем, какие права, порт
            # моста и — если сторож уже спросил — подключено ли. Снимок на
            # старте; живое состояние окно берёт из memory/.state/body.json.
            "computer": _computer_state(),
            # Брокер: есть ли у агента рука, слушает ли просьбы окно, сколько
            # их ждёт ответа. Снимок пишется на старте — «ждущих 0» здесь
            # значит «столько было при запуске», а не «сейчас».
            "broker": broker.state(),
            "tools": rows,
            "skills_index": skills_index,
        })
        # Вторая дверь к тому же файлу: он лежит в `memory`, которая выдана
        # контейнеру рекурсивно на изменение. Права ставим ПОСЛЕ записи — запись
        # идёт через os.replace, и новый файл наследует права папки, то есть
        # прежнее сужение теряется на каждом старте.
        _shut_anatomy(anatomy)
        log.info("устройство: %d рук записано для окна", len(rows))
    except Exception:
        log.exception("анатомия не записалась (продукт работает дальше)")


def _shut_anatomy(path: Path) -> None:
    """Закрыть снимок устройства от песочницы (если она поднята)."""
    try:
        import fence
        if fence.state().get("container"):
            # Секретов в этом файле больше нет, поэтому чтение остаётся всем
            # вошедшим в систему: под службой руннер работает от LocalSystem, и
            # сужение «на себя» отняло бы анатомию у окна владельца.
            fence.shut_out_container(path, share_read=True)
    except Exception:
        log.warning("анатомия не закрыта от песочницы", exc_info=True)


def _say_tree_is_busy(tree: Path, cfg: dict, holder: dict) -> None:
    """Сказать владельцу, что дерево занято другой копией. И замолчать до смены копии.

    ⚠ Молчание здесь и есть худшая половина дефекта. Адверсарий поднял двух
    руннеров на одном дереве: рождение случилось дважды, ходы перемешались в
    ленте, записка владельца досталась одной копии и осталась без ответа у
    другой — и НИ ОДИН лог не сказал о второй копии ни слова. Владелец видит не
    «два агента», а «агент сломался», и назвать причину ему нечем.

    Оболочка поднимает упавшего ребёнка снова (с растущей паузой), поэтому
    плашка пишется ОДИН РАЗ на владельца замка: иначе лента владельца забилась
    бы повторами быстрее, чем он успел бы прочесть первую.
    """
    pid = holder.get("pid")
    log.error("дерево %s занято другой копией кода агента (pid %s, %s) — не поднимаюсь",
              tree, pid, holder.get("host") or "этот компьютер")
    said = tree / "memory" / ".state" / "harness_busy.json"
    try:
        seen = json.loads(said.read_text(encoding="utf-8"))
        if isinstance(seen, dict) and seen.get("pid") == pid:
            return                       # об этой копии уже сказано
    except (OSError, ValueError):
        pass
    try:
        desk = transport.Desk(tree, STREAM, boot.owner_name(cfg),
                             str((cfg.get("owner") or {}).get("room") or "Hélène"),
                             agent_name=boot.agent_name(cfg))
        product_notices.deliver(desk, 'tree_busy', agent=boot.agent_name(cfg), pid=str(pid if pid is not None else ''))
        _write_json(said, {"pid": pid, "at": time.time()})
    except Exception:
        log.exception("не сказал владельцу, что дерево занято")


_CONFIG_WATCH_SEC = float(os.getenv("HELENE_CONFIG_WATCH_SEC", "5") or 5)


def _config_watch_forever(config_path: Path, tree: Path, code_dir: Path) -> None:
    """helene.json — на лету (25.09, C.1): смена мозга применяется без снятия службы.

    Раньше мозг проецировался в её llm.json один раз на старте (`project_brain` в
    main), и «Сохранено» в окне честно значило «после перезапуска»; под службой это
    выливалось в «сними и поставь службу заново» (Сергей, Mac). Ядро при этом
    перечитывает llm.json само на каждом вызове (llm._config по mtime) — не хватало
    только проекции. Тик — по mtime файла; проекция идемпотентна (отпечаток блока
    модели в расписке), и её собственный выбор `switch_brain` не затирается.
    """
    global _deliver_unspoken
    try:
        seen = config_path.stat().st_mtime_ns
    except OSError:
        seen = None
    while True:
        time.sleep(_CONFIG_WATCH_SEC)
        try:
            now = config_path.stat().st_mtime_ns
        except OSError:
            continue
        if now == seen:
            continue
        try:
            cfg = json.loads(boot.read_config_text(config_path))
            if not isinstance(cfg, dict):
                raise ValueError("верхний уровень должен быть объектом {…}")
        except (OSError, ValueError) as exc:
            log.warning("helene.json изменился, но не читается (%s) — мозг не трогаю", exc)
            continue
        try:
            # 1.2.5: со следом — кто сменил голос (владелец в Настройках, установщик), чтобы
            # агент не гадал, чья это воля (агент 29.09: «конфиг стёрло обновление»).
            import brain_trail
            log.info("helene.json изменился — %s",
                     brain_trail.project(tree, config_path, cfg,
                         lambda selected_tree, selected_cfg: boot.project_brain(selected_tree, selected_cfg, code_dir=code_dir)))
        except Exception:
            log.exception("мозг из изменённого helene.json не спроецировался")
            continue
        seen = now
        _deliver_unspoken = bool((cfg.get("agent") or {}).get("deliver_unspoken", True))
        if _bot is not None:
            _bot.set_agent_name(boot.agent_name(cfg))
            _bot.refresh_admission(cfg.get('telegram') or {})
        if _agent is not None and hasattr(_agent, "BOUNDARY_DELIVERS_UNSPOKEN"):
            _agent.BOUNDARY_DELIVERS_UNSPOKEN = bool(_deliver_unspoken)
        # Ревью 25.09 (A6 F11): галочка «Пост «думаю…»» тоже читается на тике — расписка
        # окна обещает применение без перезапуска, и движок обязан это держать.
        global _status_message
        _status_message = bool((cfg.get("telegram") or {}).get("status_message", False))


_LOW_PRIORITY = {"depth": 0, "before": 0}
_LOW_PRIORITY_LOCK = None


def _low_priority():
    """На время тяжёлой работы процессора (расшифровка, прогрев модели) — ниже обычного.

    26.09, у мамы владельца: четыре потока whisper на домашней машине забирали процессор
    целиком, и окно дёргалось. Ниже обычного — значит окно и всё, что делает человек,
    идут первыми, а расшифровка берёт остаток; на её длине это почти не сказывается.
    Только Windows: на POSIX nice обратно не поднять. Вложенные входы считаются —
    восстанавливает приоритет последний вышедший.
    """
    import contextlib
    import threading
    global _LOW_PRIORITY_LOCK
    if _LOW_PRIORITY_LOCK is None:
        _LOW_PRIORITY_LOCK = threading.Lock()

    @contextlib.contextmanager
    def scope():
        if os.name != "nt":
            yield
            return
        import ctypes
        kernel = ctypes.windll.kernel32
        # Псевдо-хендл процесса — 64-битный (-1): без явных типов ctypes режет его до
        # 32 бит, и Get/SetPriorityClass молча отвечают 0.
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        kernel.GetPriorityClass.argtypes = [ctypes.c_void_p]
        kernel.GetPriorityClass.restype = ctypes.c_uint32
        kernel.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.SetPriorityClass.restype = ctypes.c_int
        handle = kernel.GetCurrentProcess()
        below_normal = 0x4000
        with _LOW_PRIORITY_LOCK:
            _LOW_PRIORITY["depth"] += 1
            if _LOW_PRIORITY["depth"] == 1:
                before = int(kernel.GetPriorityClass(handle) or 0)
                _LOW_PRIORITY["before"] = before if before and before != below_normal else 0
                if _LOW_PRIORITY["before"]:
                    kernel.SetPriorityClass(handle, below_normal)
        try:
            yield
        finally:
            with _LOW_PRIORITY_LOCK:
                _LOW_PRIORITY["depth"] -= 1
                if _LOW_PRIORITY["depth"] == 0 and _LOW_PRIORITY["before"]:
                    kernel.SetPriorityClass(handle, _LOW_PRIORITY["before"])
                    _LOW_PRIORITY["before"] = 0
    return scope()


def _warm_voice_models(cfg: dict) -> None:
    """Модели голоса — в память со старта, если владелец велел держать слух между голосовыми.

    Иначе первое голосовое дня ждало загрузки полутора гигабайт (у мамы владельца 26.09 —
    14 с на семь секунд речи). Ниже обычного приоритета и в своём потоке: старт движка
    и первый ход этого не ждут. Голос ответа (piper) греется там же, если включён, —
    через загрузчик голоса, а не через синтез: пробный файл в media/tts не нужен.
    """
    import threading
    voice_cfg = dict(cfg.get("voice") or {})
    stt = (voice_cfg.get('recognition') != 'codex' and bool(_voice_state.get("ready"))
           and bool(voice_cfg.get("keep_loaded")))
    tts = False  # XTTS loads in the supervisor-owned isolated model process.
    if not (stt or tts):
        return

    def run() -> None:
        said: dict = {}
        try:
            import importlib
            media_audio = importlib.import_module("media_audio")
            from localharness.whisper_residency import install
            install(media_audio)
            with _low_priority():
                if stt:
                    said.update(media_audio.warm(stt=True, tts=False))
                if tts:
                    speaker = media_audio.get_default_backend().tts
                    loader = getattr(speaker, "_get_voice", None) or getattr(
                        getattr(speaker, "primary", None), "_get_voice", None)
                    if callable(loader):
                        loader()
                        said["tts"] = "loaded"
                    else:
                        said["tts"] = "no-loader"
        except Exception:
            log.debug("прогрев голоса не прошёл — загрузится при первом голосовом", exc_info=True)
            return
        log.info("голос: прогрев со старта — %s",
                 ", ".join(f"{k}: {v}" for k, v in said.items()) or "нечего греть")

    threading.Thread(target=run, name="voice-warm", daemon=True).start()


def _desk_control():
    """`deskd.control` — файловый протокол надзора, общий с каналом и serverboot."""
    app_dir = Path(__file__).resolve().parent.parent
    if str(app_dir) not in sys.path:
        sys.path.insert(1, str(app_dir))
    from deskd import control  # noqa: PLC0415
    return control


def _supervisor_forever(tree: Path) -> None:
    """Движок — исполнитель просьбы «перезапустить» на этой машине (26.09).

    До этого просьба из окна (`/api/supervisor/restart`) на Windows и Mac получала отказ
    «надзора нет — перезапуск делается кнопкой окна», а кнопка окна под службой была
    нулевым действием: окно детей службы не держит. Теперь движок сам бьётся в записке
    надзора, берёт просьбу и выходит кодом RESTART_EXIT_CODE между ходами; поднимает
    его тот, кто держит, — окно или служба, — с перечитанными настройками. Реле движок
    не держит: его оболочка и служба перечитывают на лету сами.
    """
    try:
        control = _desk_control()
    except Exception:
        log.exception("протокол надзора не загрузился — просьбы о перезапуске не читаются")
        return
    while True:
        try:
            _supervisor_tick(tree, control)
        except Exception:
            log.debug("тик надзора не прошёл", exc_info=True)
        time.sleep(2.0)


def _start_supervisor(tree: Path) -> bool:
    """Поднять поток надзора — если надзор не кто-то другой. -> поднят ли.

    На сервере надзор — serverboot (метка HELENE_SUPERVISOR), и просьбы окна берёт он:
    реле и канал держит тоже он. Вторая рука на том же столе (1.1.0) брала «перезапусти
    реле» и отвечала «реле держит не движок», а записку надзора перебивала своей каждые
    две секунды — окно видело то его детей, то одного движка.
    """
    if os.environ.get("HELENE_SUPERVISOR") in ("serverboot", "python-owner"):
        log.info("надзор: %s — просьбы окна берёт он", os.environ["HELENE_SUPERVISOR"])
        return False
    import threading
    threading.Thread(target=_supervisor_forever, args=(tree,), name="supervisor",
                     daemon=True).start()
    return True


def _supervisor_tick(tree: Path, control) -> bool:
    """Один тик: записка о себе, просьба со стола, расписка. -> взведён ли перезапуск."""
    control.beat(tree, "engine", _STARTED_UTC,
                 [{"role": "runner", "pid": os.getpid(), "busy": bool(_busy["busy"])}])
    request = control.take_request(tree)
    if not request or str(request.get("action") or "") != "restart":
        return False
    target = str(request.get("target") or "")
    if target in ("runner", "all"):
        _restart_wanted[0] = True
        control.receipt(tree, request, True,
                        "движок выйдет между ходами и поднимется заново с перечитанными "
                        "настройками")
        log.warning("надзор: просьба перезапустить (%s, от %s) — выйду между ходами",
                    target, request.get("by") or "owner")
        return True
    if target == "relay":
        control.receipt(tree, request, False,
                        "реле держит не движок: оболочка и служба применяют его настройки "
                        "на лету сами")
    else:
        control.receipt(tree, request, False, f"так перезапускать нечего: {target}")
    return False


#: Свёртка по кнопке идёт одна за раз: вторая просьба ждёт, пока кончится первая.
_FOLD_BUSY = [False]
_FOLD_ACTIVE = [None]


def _fold_tick(tree: Path) -> None:
    """Retired owner control: compaction belongs to the current agent turn."""
    return


def _write_reader(inbox: Path) -> None:
    """Every activity update retains the current worker and fold identity."""
    _write_json(inbox / ".reader.json", {
        "pid": os.getpid(), "at": time.time(), "started": _STARTED_UTC,
        "code": str(Path(_agent.__file__).resolve().parent) if _agent is not None else "",
        "code_context": _CODE_CONTEXT,
        "autonomy": {"protocol": 1, "paused": owner_stop.paused(), "stopped": owner_stop.stopped()},
        "fold": _FOLD_ACTIVE[0],
        "busy": bool(_busy["busy"]), "run": str(_busy["run"] or ""),
        "since": float(_busy["since"] or 0.0), "chat_id": _busy["chat_id"],
        "source_id": _busy.get("source_id", "")})


def _heartbeat_forever(inbox: Path) -> None:
    """Квитанция читателя — фоном и с занятостью.

    deskapp по ней решает две вещи: жив ли руннер (возраст `at`) и думает ли агент
    прямо сейчас (`busy`). Раньше квитанция писалась из главного цикла — и во
    время долгого хода старела, так что окно считало живой руннер мёртвым.
    """
    while True:
        try:
            # Тем же ударом подтверждаем замок на дереве: живой владелец замка
            # обязан отмечаться, иначе брошенный замок держал бы дерево вечно.
            boot.refresh_tree_lock()
            _write_reader(inbox)
        except Exception:
            # ⚠ Было log.debug при жёстко прибитом уровне INFO: окно рисовало
            # красное «Не запущен» над живым руннером, а в собранном владельцем
            # логе не было НИ ОДНОЙ строки о причине. Частота ограничена
            # интервалом сердцебиения — залива не будет.
            log.warning("квитанция читателя не записалась", exc_info=True)
        time.sleep(_HEARTBEAT_SEC)


def _retention_forever() -> None:
    """Ретенция прогонов — суточным тиком, потому что вешать её больше некуда.

    ⚠ В ЯДРЕ ЭТОГО МЕСТА НЕТ. Там ретенцию зовёт `sleep.run_scheduled`, а в издании
    `run_scheduled` не зовёт никто из работающего кода: он есть только в
    `mtproto_runner.py`, которого продуктовый харнесс не запускает. То есть перенос
    модуля без своей точки запуска дал бы «ретенция есть», а на диске — ничего.
    Замер прода 12.09: 29,5 ГБ в прогонах, из них 28,7 ГБ — снимки `results/`,
    +1 ГБ в сутки.

    Тик — сутки, и первый проход через минуту после старта: окно чаще всего
    открывают и закрывают, и ретенция, назначенная «ночью», не случилась бы никогда.
    """
    first = True
    while True:
        time.sleep(60.0 if first else 24 * 3600.0)
        first = False
        try:
            if str(os.getenv("PRAXIS_RUNS_RETENTION", "on") or "on").strip().lower() in {
                    "0", "off", "false", "no"}:
                continue
            import runs_prune
            budget = float(os.getenv("PRAXIS_RUNS_RETENTION_BUDGET", "600") or 600)
            report = runs_prune.prune(Path(_tree) if _tree else None, budget_seconds=budget)
            line = runs_prune.report_line(report)
            # Молчать нельзя в обе стороны: и когда сняли, и когда не тронули
            # ничего. Именно молчание держало незамеченным то, что на Windows
            # ретенция не работала вовсе.
            log.info("ретенция запусков: %s", line)
            for err in (report.get("errors") or [])[:3]:
                log.warning("ретенция запусков: %s", err)
        except Exception:
            log.warning("ретенция запусков не прошла", exc_info=True)


def _keat_care_forever() -> None:
    """Ротация эпох КЕАТ (1.0.0) — раз в час, первый проход через минуту после старта.

    Снимки обслуженных вызовов пишутся на КАЖДЫЙ вызов модели; суточного тика ретенции
    прогонов им мало (у неё в проде это 8,5 ГБ за две недели). Сама ротация —
    `boot.prune_keat_epochs`: эпоха целиком, свежие и идущие не трогаются.
    """
    first = True
    while True:
        time.sleep(60.0 if first else 3600.0)
        first = False
        if _tree is None:
            continue
        try:
            report = boot.prune_keat_epochs(Path(_tree))
            if report.get("removed") or report.get("errors"):
                log.info("КЕАТ: эпох снято %d (%.1f МБ), оставлено %d%s",
                         report.get("removed", 0), report.get("freed_bytes", 0) / 1048576,
                         report.get("kept", 0),
                         f"; ошибки: {report['errors'][:3]}" if report.get("errors") else "")
        except Exception:
            log.warning("КЕАТ: ротация эпох не прошла", exc_info=True)


def _recall_care_forever() -> None:
    """Заявки на пересборку индекса памяти — раз в 15 минут, первый проход через 90 с.

    ⚠ С 1.0.1 (её memory_fts v8, 13.09) явный recall больше НЕ пересобирает индекс сам:
    отсутствующая, занятая или отставшая база оставляет заявку `recall_refresh.json` и
    отвечает тем, что есть, а исполняет заявку обслуживание — `memory_index.build` под
    замком сборщика. У неё это ночь; в издании ночь редкость (окно на ночь закрывают),
    и без этого потока вопрос к памяти после сбоя базы отвечал бы пустотой до ближайшего
    сна. База свежей установки строится здесь же, а не в первом вопросе к памяти.
    Поток, а не шаг главного цикла: пересборка — минуты на большом корпусе, ходы ждать
    её не должны; двух сборщиков не бывает — это держит замок сборщика в `memory_fts`.
    """
    first = True
    while True:
        time.sleep(90.0 if first else _RECALL_CARE_SEC)
        first = False
        _recall_care_once()


def _recall_care_once() -> str:
    """Один проход обслуживания индекса памяти. -> idle | built | busy | failed."""
    if _agent is None:
        return "idle"
    try:
        import memory_fts
        import memory_index
        mem = Path(memory_index.MEM_DIR)
        database = mem / ".state" / "recall.sqlite3"
        if database.exists() and not memory_fts.refresh_requested(memory_dir=mem):
            if memory_fts._meta(database).get("edition_projection") == "group.v2-flat.v1":
                return "idle"
            memory_fts.request_refresh(memory_dir=mem, reason="edition-projection-upgrade")
        started = time.monotonic()
        built = memory_index.build()
        fts = built.get("fts") or {}
        if built.get("fts_error"):
            # Ревью 26.09 (W3 S10, W2 S2): сбой пересборки — не «другой сборщик».
            log.warning("память: пересборка индекса упала (%s) — заявка сохранена, повтор "
                        "через %d мин", built["fts_error"], int(_RECALL_CARE_SEC // 60))
            return "failed"
        if not fts:
            log.info("память: пересборку индекса держит другой сборщик — повторю "
                     "через %d мин", int(_RECALL_CARE_SEC // 60))
            return "busy"
        log.info("память: индекс пересобран по заявке за %.1f с — источников %s, "
                 "фрагментов %s", time.monotonic() - started, fts.get("sources"),
                 fts.get("chunks"))
        return "built"
    except Exception:
        log.warning("память: заявка на пересборку индекса не обслужена (повтор через "
                    "%d мин)", int(_RECALL_CARE_SEC // 60), exc_info=True)
        return "failed"


def _sleep_cycle_on() -> bool:
    return str(os.getenv("PRAXIS_SLEEP_CYCLE", "on") or "on").strip().lower() not in {
        "0", "off", "false", "no"}


def _window_once(inbox, processed, *, before_admit=None, nominate=None):
    """One admitted note. A pending voice or seal must not block a ready note."""
    for path in sorted(inbox.glob('*.md')):
        if path.name.startswith('.tmp-'):
            continue
        try:
            local = transport.is_room(_inbox_target(path.stem))
            enrolled = local and _dialogue_store() is not None
            if local and (processed / (path.name + '.batch.json')).exists():
                # Crash between binding and rename. Only that run can ACK it.
                continue
            blob = _note_bytes(path)
        except OSError:
            continue
        verdict, why = _seal_claim(path, blob=blob)
        if verdict is None:
            continue
        if verdict is False:
            _reject_note(path, why)
            continue
        message = _message_text(blob)
        if nominate is not None:
            if not message:
                continue
            try:
                vote = nominate(path, blob)
            except OSError:
                return False
            if vote is None:
                continue
            if not vote:
                return False
        try:
            if not _prepare_note_voice(path, message, processed):
                if nominate is not None:
                    return False
                continue
            if before_admit is not None:
                before_admit()  # the owner could have paused during voice admission
            if enrolled or (local and _continuity is not None):
                # Do not let age-based adoption consume a crash after rename.
                _note_tries_bump(processed, path.name, 0, stage='life' if enrolled else 'ready')
            os.replace(path, processed / path.name)
        except OSError:
            if nominate is not None:
                return False
            continue
        _handle_note(processed / path.name, message, processed)
        return True
    return False


def _telegram_slice(*, night=None, nomination=None):
    if _bot is None or owner_stop.paused():
        return False
    reserved = False
    for chat_id, since in _bot.take_slice(night=night, nomination=nomination):
        if owner_stop.paused() or _restart_wanted[0]:
            break  # the durable input remains outstanding
        try:
            if since is not None:
                log.info('telegram queue_ms=%.2f', (time.monotonic() - since) * 1000)
            reserved = True  # even a failing turn consumes this stage's one loan
            token = telegram_inputs.NIGHT_POLICY.set(night)
            try:
                handle_bot(chat_id)
            finally:
                telegram_inputs.NIGHT_POLICY.reset(token)
        except Exception:
            log.exception('Telegram turn retained [%s]', chat_id)
    return reserved


_night_telegram_next = False  # single consumer; reset at the start of each night


def _night_handover(stage, *, choices=None):
    """Park this exact synchronous stack. No sleep credentials enter the chat."""
    import contextvars
    import sleep as tree_sleep
    def check():
        if owner_stop.paused() or _restart_wanted[0] or not _sleep_cycle_on():
            raise tree_sleep.NightInterrupted(stage)
    def take():
        global _night_telegram_next
        policy = os.getenv('PRAXIS_NIGHT_HANDOVER', 'off').strip().lower()
        if policy not in ('owner', 'dm', 'addressed', 'ask') or _tree is None:
            return False
        inbox = Path(_tree) / 'memory/.control/desk_inbox'
        if policy == 'ask':
            return choices is not None and choices.offer(sys.modules[__name__], inbox, check, stage)
        # At most one loan per stage. Alternate on contention, not on time:
        # a perpetually busy window cannot consume every Telegram opportunity.
        if _night_telegram_next and _telegram_slice(night=policy):
            _night_telegram_next = False
            return True
        check()
        if _window_once(inbox, inbox / 'processed', before_admit=check):
            _night_telegram_next = True
            return True
        check()
        return not _night_telegram_next and _telegram_slice(night=policy)
    check()
    try:
        return contextvars.Context().run(take)
    finally:
        _set_busy(True, 'sleep')
        check()


def _sleep_due() -> None:
    """Её ночной цикл (`sleep.run_scheduled`) — шагом главного цикла, МЕЖДУ ходами.

    ⚠ ДО 1.0.1 СНА В ИЗДАНИИ НЕ БЫЛО ВОВСЕ. В ядре его заводят часы `mtproto_runner`
    (`_sleep_once` → `sleep.run_scheduled` под общим замком `_ONE_MIND`), а продуктовый
    харнесс этот раннер не запускает. 17.09 отсюда достали только ретенцию прогонов
    (`_retention_forever`); консолидация дня, формирование, ночная ревизия характера,
    мётла inbox, сводка прожитого дня, карта памяти с её индексом и инвентаризация
    компьютера не случались никогда — и нигде не было решения, что так надо.

    Шаг главного цикла, а не поток: сон переписывает то, из чего она думает, и обязан
    идти между ходами. PRAXIS_NIGHT_HANDOVER разрешает уступить ход на границе
    законченного этапа. Когда — решает её `sleep.due`: окно PRAXIS_SLEEP_WINDOW
    (4–6 по часам машины — `boot.local_tz_name`) и не чаще раза в ~20 ч; если компьютер в
    это время спал или программа была выключена — догон через 48 ч, но не раньше десяти
    минут после старта. Пауза фона (`appetite.background_hold`) откладывает сон её же
    правилом внутри `run_scheduled`. Выключатель — PRAXIS_SLEEP_CYCLE=off.

    ⚠ Ревью 26.09 (W3 S1): сверх её правил сон издания ждёт тишины владельца
    (`_SLEEP_IDLE_SEC`, 20 минут без ходов) — иначе догон через 48 ч приходился на
    середину разговора, и агент немел на время сна, пока владелец за компьютером.
    """
    global _night_telegram_next
    if _restart_wanted[0] or owner_stop.paused() or _agent is None or not _brain_ready() or not _sleep_cycle_on():
        return
    import sleep as tree_sleep
    if not tree_sleep.due(None, _STARTED_AT):
        return
    quiet = time.time() - _LAST_ACTIVITY[0]
    if quiet < _SLEEP_IDLE_SEC:
        log.info("сон: пора, но владелец был рядом %d мин назад — жду %d мин тишины",
                 int(quiet // 60), int(_SLEEP_IDLE_SEC // 60))
        return
    log.info("сон: пора — ночной цикл начинается")
    _night_telegram_next = False
    _set_busy(True, "sleep")
    try:
        if hasattr(tree_sleep, 'NightInterrupted'):
            from localharness.night_choice import Choices
            choices = Choices()
            summary = tree_sleep.run_scheduled(handover=lambda stage: _night_handover(stage, choices=choices))
        else:
            summary = tree_sleep.run_scheduled()
    finally:
        _set_busy(False)
    log.info("сон: %s", str(summary or "")[:1200])


def _sleep_seed_once() -> None:
    """Отсчёт сна — с первого запуска этой установки, а не «сна не было никогда».

    26.09 (ревью W3 S1): до 1.0.1 сна в издании не было, `sleep.json` нет, её `last_run_ts`
    — ноль, и у каждого обновившегося первый сон начинался через полчаса после старта —
    днём, посреди работы. Теперь первый сон — в ближайшее окно по часам машины."""
    if _agent is None or not _sleep_cycle_on():
        return
    try:
        import sleep as tree_sleep
        if tree_sleep.STATE_PATH.exists():
            return
        now = time.time()
        tree_sleep._state_save(last_run_ts=now, seeded_at=now,
                               seeded_by="helene: отсчёт с первого запуска")
        log.info("сон: отсчёт начат с этого запуска — первый сон в ближайшее окно")
    except Exception:
        log.warning("сон: отсчёт не засеялся — первый сон решит её умолчание", exc_info=True)


def _set_busy(on: bool, run: str = "", *, chat_id: str = "", source_id: str = "") -> None:
    # Preserve the ingress identity if the initial busy claim gains its run id.
    if on and run and _busy.get("busy") and not _busy.get("run") and _busy.get("chat_id") == str(chat_id):
        source_id = source_id or _busy.get("source_id", "")
    state = bool(on), str(run or ""), str(chat_id) if on else ""
    if state == (_busy.get("busy"), _busy.get("run"), _busy.get("chat_id")) and not source_id:
        # Heartbeat owns freshness. Publishing an unchanged idle status here
        # used to wake our own inbox watch and spin the entire consumer loop.
        return
    # Тишина владельца для сна: начало любого хода и конец НАСТОЯЩЕГО хода. Холостое
    # `_set_busy(False)` (его зовёт `_resume_due` на каждом проходе) тишину не нарушает.
    if (on and str(run or "") != "sleep") or (
            not on and _busy["busy"] and _busy["run"] != "sleep"):
        _LAST_ACTIVITY[0] = time.time()
    _busy["source_id"] = str(source_id) if on else ""
    _busy["busy"], _busy["run"] = bool(on), str(run or "")
    _busy["since"] = time.time() if on else 0.0
    _busy["chat_id"] = str(chat_id) if on else ""
    if _tree is None:
        return
    try:
        inbox = Path(_tree) / "memory" / ".control" / "desk_inbox"
        _write_reader(inbox)
    except Exception:
        # Голое `pass` здесь означало, что «окно считает руннер мёртвым» —
        # диагноз без единой строки в логе. Молчать об этом нельзя.
        log.warning("квитанция занятости не записалась", exc_info=True)


def _resume_due() -> None:
    """Следующий шаг уже существующих задач — в том же потоке, что окно и бот."""
    if _forge_events is not None and _forge_events.suppress_dedicated_handoff():
        return
    if owner_stop.paused() or _continuity is None or not _brain_ready():
        return
    try:
        _continuity.resume_due()
    finally:
        _set_busy(False)


def _guard_telegram_send() -> None:
    run_id, started = control_watch.active_delivery() or (
        str(_busy.get('run') or ''), float(_busy.get('since') or 0))
    if run_id and _agent is not None and control_watch.cancelled(_agent._runs().status(run_id)):
        from telegram_retry import DeliveryCancelled
        raise DeliveryCancelled('Ход отменён владельцем; отправка прекращена.')
    if _tree is not None and control_watch.pending_interrupt(Path(_tree), run_id, started):
        from telegram_retry import DeliveryCancelled
        raise DeliveryCancelled('Отправка отменена владельцем во время ожидания Telegram.')


_BIRTH_NOTE = (
    "Это твой первый запуск {where}. Ты — {agent}, твой владелец — {owner}, "
    "и {owner} говорит с тобой в этом окне.\n\n"
    "Где ты: твой дом — папка {home}. В ней soul/ (конституция и навыки), memory/ "
    "(память: пока пустая), workspace/ (рабочая папка; здесь начинается рука shell). "
    "Рядом — tree/ (твой код) и app/ (программа, которая тебя поднимает). Сервера, "
    "докера и папки /app здесь нет: если описание руки или навык говорят о них — это "
    "наследство твоего кода, а не этот компьютер.\n\n"
    "Осматриваться командами не нужно: карта уже перед тобой, а подробности — в "
    "навыке home-map и в КАК-УСТРОЕН-HELENE.md. Поздоровайся с {owner} в двух-трёх "
    "фразах: кто ты, что умеешь здесь, — и спроси, с чего начать.")
# Исходы `end_turn` (done | wait | blocked) — машинная строка конца хода, а не речь.
_OUTCOME_PREFIXES = ("done", "wait", "blocked")


def _tail_lines(path: Path, count: int) -> list[str]:
    """Последние `count` строк файла, не читая его целиком.

    ⚠ `read_text().splitlines()` на turns.jsonl — это чтение всего файла ради
    пяти строк (замер: 38 МБ за 131 мс против 12 мс у хвоста), и оно же роняло
    доставку слова UnicodeDecodeError на одном битом байте В НАЧАЛЕ файла.
    """
    from jsonl_tail import tail_lines
    return tail_lines(path, count)


def _turn_record(chat_id: str) -> dict:
    """Запись только что состоявшегося хода этой комнаты из её же turns.jsonl.

    Дерево пишет запись (`turns.record`) ДО того, как вернуть конверт, поэтому на
    границе она уже лежит последней строкой этой комнаты. Хвост в 12 строк — с
    запасом на ходы других комнат, которые могли лечь между стартом и концом.
    """
    if _tree is None:
        return {}
    lines = _tail_lines(Path(_tree) / "memory" / ".state" / "turns.jsonl", 12)
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("chat_id") or "") == str(chat_id):
            return row
    return {}


# Как ход кончился, если рука reply не говорила и конверт пуст (см. boundary_word).
WORD = "word"          # у неё было слово — доставляем его как её реплику
SILENCE = "silence"    # позвала stay_silent: молчание — её решение
BLANK = "blank"        # ход закрылся без слова для окна — факт, не решение


def boundary_word(row: dict) -> tuple[str, str]:
    """Classify a turn with no explicit reply; never publish its internal note.

    ``held=unspoken`` means the model did not use reply. Its ``note`` is
    internal, even if it looks like prose or contains repeated end_turn
    prefixes. Tool traces may be truncated, so they cannot authorize delivery.
    Explicit replies are delivered separately by the callers; the legacy
    deliver_unspoken opt-in (including birth) must not turn notes into speech.
    ``held=voice`` still represents a deliberate stay_silent decision.
    """
    held = str(row.get("held") or "").strip().lower()
    if held == "voice":
        return SILENCE, " ".join(str(row.get("why") or "").split())
    return BLANK, ""


_UPDATE_TRIES = 3          # столько ходов по записке обновления, дальше — только записка
_UPDATE_RETRY_SEC = 120.0  # пауза между ними: мозг, упавший на минуту, успевает подняться


def _source_update_turn(source_id: str, *, speaker: str, origin_text: str) -> str:
    """Persist the current work event before the ordinary turn reads its tape.

    origin_text supplies recall and authority, not the current conversation.
    A stable source_id deduplicates replay in both archive and life memory.
    """
    now = _now()
    desk = _room(STREAM)
    desk.archive(origin_text, outgoing=False, now=now, sender=speaker, source_id=source_id)
    desk.life(origin_text, direction='in', actor=speaker, source_id=source_id, now=now)
    return _turn_in_window(source_id, speaker=speaker, origin_text=origin_text)


@_frame_pinned
def _update_report_due() -> None:
    """Испытание или итог обновления на сервере — записка в окно и ход агента (27.09).

    Как при рождении: записка ложится в память ОДИН раз, а «рассказано» ставится только
    по факту состоявшегося хода. Упавший ход (мозг недоступен, раннер убит посреди)
    повторяется — до трёх раз с паузой: на испытании молчание агента значит откат, и
    потерять записку «проверь себя» из-за одной ошибки модели — значит откатить рабочую
    версию. У испытания и итога одного плана — разные `source_id`: с одинаковым память
    жизни сочла бы итог повтором испытания и не записала бы его.
    """
    if _tree is None or _desk is None:
        return
    from localharness import source_update
    if source_update.pending(_tree):
        source_update.notify_due(_tree,_source_update_turn)
        return
    receipt = updates.pending_report(_tree)
    if receipt is None:
        return
    plan_id, state = str(receipt.get("id") or ""), str(receipt.get("state") or "")
    inspect = receipt.get("kind") == "package" or state == "done"
    request = None
    if inspect:
        import update_inspection
        request = update_inspection.ensure(_tree, receipt)
        if request.get("state") == "reported":
            updates.mark_reported(_tree, receipt, done=True, noted=True)
            return
    mark = updates.report_mark(_tree, receipt)
    same = mark.get("id") == plan_id and mark.get("state") == state
    tries = int(mark.get("tries") or 0) if same else 0
    if inspect and tries >= _UPDATE_TRIES:
        if request.get("state") != "needs_attention":
            update_inspection.attention(_tree, request['id'])
        return
    if same and time.time() < float(mark.get("retry_at") or 0.0):
        return
    import owner_stop
    noted = same and mark.get('noted')
    if noted and owner_stop.paused():
        return

    def render():
        note = updates.report_note(receipt, owner=_speaker or None, agent=_agent)
        if inspect:
            goals = "\n".join(f"- {g['id']}: {g['title']}" for g in request["goals"])
            note += (_frame_word('native.updates.inspection', '\nПросьба осмотра {p0}. Проверь фактическую реализацию этих целей и названных багов:\n{p1}\nРукой update_inspection(action=status) перечитай просьбу; затем report с итогом и следом по каждому пункту. Приёмка передана тебе: самостоятельно проверь пользовательский путь доступными инструментами, включая headless-проверки, и представь результат владельцу как доказательство. Не проси владельца провести проверку или снова разрешить уже порученную приёмку. Чего не смог проверить, обозначь unverified с причиной. Расскажи владельцу итог рукой reply. Завершение хода или молчание не закрывает просьбу осмотра.', p0=f"{request['id']}", p1=f'{goals}'))
        return note

    language = getattr(_agent, 'frame_language', None)
    server_language = (request or {}).get('server_language')
    if server_language and server_language in getattr(language, 'LANGUAGES', ()):
        with language.use(server_language):
            note = render()
    else:
        note = render()
    now = _now()
    source_id = f"update-{plan_id or int(now.timestamp())}-{state}"
    installed = receipt.get('kind') == 'package' and state == 'installed'
    saved = None
    if installed:
        from localharness import dialogue_continuity
        saved = dialogue_continuity.archived_update(_tree, source_id)
        if saved and saved['text'] != note:
            # A language change must not rewrite the original. Only admit a
            # local catalogue rendering, never arbitrary text from the archive.
            for code in getattr(language, 'LANGUAGES', ()):
                with language.use(code):
                    if render() == saved['text']:
                        note = saved['text']
                        break
            else:
                raise ValueError('Installation letter does not match this inspection')
    if not noted:
        # Persist the identity *with* the text. A crash before mark_reported
        # can then replay the life write without duplicating the chat row.
        display = {}
        if installed:
            from localharness import product_notices
            display = dict(system=True, kind='update', display_notice=product_notices.recipe(
                'update', previous=receipt.get('from_version') or '?', version=receipt['to_version']))
        if saved:
            now = dt.datetime.fromisoformat(saved['timestamp'])
        else:
            _desk.archive(note, outgoing=False, now=now, sender="Hélène", source_id=source_id, **display)
        _desk.life(note, direction="in", actor="Hélène", source_id=source_id, now=now,
                   required=bool(display))
        if saved and _dialogue_store() is None and not any(
                row.get('source_id') == source_id and row.get('direction') == 'in'
                for row in _life.hot_records(STREAM)):
            # An append-before-state crash can leave a deduplicated event
            # without a hot row in legacy mode only. SQL owns its own cut.
            _life.rebuild_state(STREAM)
        log.info("обновление: %s (%s → %s) — записка в окне", state,
                 receipt.get("from_version"), receipt.get("to_version"))
    if owner_stop.paused():
        if not noted:
            updates.mark_reported(_tree, receipt, done=False, tries=tries, noted=True)
        return
    review = globals().get("_self_review")
    if review is not None:
        review.observe_update(receipt)
    try:
        import llm
        brain = bool(llm.configured())
    except Exception:
        brain = False
    if not brain:
        wait=inspect
        updates.mark_reported(_tree, receipt, done=not wait, tries=tries, noted=True, retry_at=time.time()+_UPDATE_RETRY_SEC)
        log.info("обновление: мозг ещё не настроен — %s",'записка лежит, ход подождёт' if wait else 'только запиской')
        return
    tries += 1
    # До хода — «записка лежит, попытка N»: убитый посреди хода раннер не положит её
    # второй раз, а последняя попытка закрывает отметку и без удачи.
    package=receipt.get('kind')=='package'
    retry=_UPDATE_RETRY_SEC if not package else min(3600,_UPDATE_RETRY_SEC*2**min(tries-1,5))
    updates.mark_reported(_tree, receipt, done=not inspect and not package and tries >= _UPDATE_TRIES, tries=tries, noted=True,
                          retry_at=time.time() + retry)
    outcome = "failed"
    try:
        # A completed server update also needs a receipt-bound inspection.
        # A newer message can have occupied the window during a pause.
        outcome = _turn_in_window(source_id, speaker=updates.SYSTEM_SPEAKER, origin_text=note,
                                  package_update=request['id'] if inspect else '')
    except Exception:
        log.exception("обновление: ход по записке упал")
    saved_inspection = update_inspection.read(update_inspection.path(_tree)) if inspect else {}
    inspected = (inspect and saved_inspection.get("id") == request.get("id")
                 and saved_inspection.get("state") == "reported" and update_inspection.valid_request(saved_inspection))
    if inspected or (not inspect and outcome == "spoken"):
        updates.mark_reported(_tree, receipt, done=True, tries=tries, noted=True)
    log.info("обновление: ход агента по записке — %s (попытка %d из %d)", outcome, tries, _UPDATE_TRIES)


_BIRTH_TRIES = 5           # столько попыток первого хода, дальше — словами владельцу


@_frame_pinned
def _birth_note(*, note_written: bool = False) -> str:
    """Записка первого запуска в память комнаты. -> source_id для хода.

    Это обычный ход в комнате окна, только записка приходит не от владельца, а от
    Hélène: так она честно лежит в памяти как событие первого запуска, а ответ
    идёт тем же путём, что и любой другой (рука reply в окно; возврат хода —
    доставляем мы).

    `note_written=True` — записка уже в памяти с прошлой, недоведённой попытки:
    класть её второй раз нельзя, иначе новорождённый читает в своей ленте, что он
    рождается второй раз (живой прогон: три записки на три попытки).
    """
    now = _now()
    source_id = f"birth-{int(now.timestamp() * 1000)}"
    if not note_written:
        # Предлог — внутри подстановки: при пустом platform.node() шаблон
        # «на устройстве {device}» давал «на устройстве этот компьютер».
        device = platform.node()
        # 26.09: паспорт вместо «осмотрись». Первый ход у мамы владельца ушёл на поиски
        # своей папки по чужим адресам (135 с, семь команд, `/app`): агент офигевал,
        # кто он и где. Теперь дом, имена и границы названы в самой записке.
        note = _frame_word('native.runner.birth_note', _BIRTH_NOTE, where=_frame_word('native.runner._birth_note.2476', 'на устройстве {p0}', p0=f'{device}') if device
                                  else _frame_word('native.runner._birth_note.2477', 'на этом компьютере'),
                                  agent=_agent_name, owner=_speaker,
                                  home=str(_tree) if _tree else _frame_word('native.runner._birth_note.2479', 'рядом с программой'))
        _desk.archive(note, outgoing=False, now=now, sender="Hélène")
        _desk.life(note, direction="in", actor="Hélène", source_id=source_id, now=now)
    return source_id


#: Начало записки рождения — по нему `retire_birth_note` узнаёт её строку в ленте.
_BIRTH_PREFIX = "Это твой первый запуск"
_birth_active = False


def _retire_birth_note(marker: Path, state: dict) -> None:
    """Записка первого запуска — в служебную плашку окна (1.2.3), один раз.

    Первый ход читает её из ленты; дальше она висела в чате длинным «паспортом» и
    приходила агенту в ленте каждого хода. Отметка `note_retired` в born.json — чтобы
    не перечитывать архив на каждом старте.
    """
    if state.get("note_retired"):
        return
    try:
        changed = _desk.retire_birth_note("Hélène", _birth_prefixes())
        _write_json(marker, {**state, "note_retired": True})
        if changed:
            log.info("рождение: записка первого запуска стала плашкой окна (%d)", changed)
    except Exception:
        log.warning("записка первого запуска осталась в ленте — попробую на следующем старте",
                    exc_info=True)


def _maybe_birth(tree: Path) -> None:
    """Рождение — ровно один РАЗ и ровно по факту состоявшегося хода.

    ⚠ Здесь было два зеркальных дефекта одного шва.
      * Отметка писалась БЕЗУСЛОВНО после `handle_birth()`, а провал хода наверх
        не уходит никогда (`_run_turn` ловит всё сам). Реле на холодной машине не
        успевало подняться -> APIConnectionError -> в окне «⚠ ход не состоялся» и
        в логе «рождение: первый ход состоялся». Перезапуск не помогал: born.json
        уже написан, представиться агент не мог никогда, и лечилось это только
        удалением файла руками, о чём нигде не сказано.
      * Записка рождения ложилась в память ДО хода, а отметка после: убитый
        посреди первого хода руннер рождал агента заново, со второй запиской.
    Теперь отметка — это состояние: `in_progress` до хода (защищает от второй
    записки), `done` — только когда ход СОСТОЯЛСЯ, `gave_up` после пяти попыток,
    и тогда владельцу говорится словами, что делать.
    """
    global _birth_active
    marker = tree / "memory" / ".state" / "born.json"
    state: dict = {}
    if marker.exists():
        try:
            loaded = json.loads(marker.read_text(encoding="utf-8"))
            state = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            state = {}
        # Старая отметка (без поля state) — рождение состоялось по прежним правилам.
        if str(state.get("state") or "done") in ("done", "gave_up"):
            if str(state.get("state") or "done") == "done":
                _retire_birth_note(marker, state)
            return
    try:
        import llm
        if not llm.configured():
            log.info("рождение отложено: мозг не настроен — представлюсь при первом "
                     "запуске с ключом")
            return
    except Exception:
        log.warning("рождение отложено: модуль llm не опросился", exc_info=True)
        return
    tries = int(state.get("tries") or 0) + 1
    outcome = "failed"
    try:
        # Порядок важен: записка ложится в память, и ТОЛЬКО ПОСЛЕ этого отметка
        # говорит «записка есть». Убитый между этими шагами руннер положит записку
        # заново — это дешевле, чем ход по пустому разговору.
        source_id = _birth_note(note_written=bool(state.get("note_written")))
        _write_json(marker, {"state": "in_progress", "tries": tries,
                             "note_written": True,
                             "at": _now().isoformat(timespec="seconds"),
                             "agent": _agent_name, "owner": _speaker})
        _birth_active = True
        try:
            outcome = _turn_in_window(source_id, speaker="Hélène", birth=True)
        finally:
            _birth_active = False
    except Exception:
        log.exception("первый ход при рождении упал")
    if outcome in ("spoken", "silent", "deferred"):
        done = {"state": "done", "tries": tries, "at": _now().isoformat(timespec="seconds"),
                "agent": _agent_name, "owner": _speaker}
        try:
            _write_json(marker, done)
        except Exception:
            # Ход СОСТОЯЛСЯ (деньги потрачены, слово сказано) — отметка не легла.
            # Повтор рождения на следующем старте дешевле, чем падение руннера.
            log.exception("отметка рождения не записалась")
        # Отложенный ход ещё продолжится по своему снимку — записку в плашку
        # переводит следующий старт, а не этот.
        if outcome != "deferred":
            _retire_birth_note(marker, done)
        log.info("рождение: первый ход состоялся (%s)", outcome)
        if outcome == "silent":
            # Ход был, слова не было (агент закрыл его `end_turn` без реплики —
            # его право). Но окно первого запуска, где вообще ничего нет, читается
            # как поломка, а машинную строку исхода выдавать за его слово нельзя.
            # Молчание по решению (`stay_silent`) плашку уже получило в
            # _turn_in_window; здесь — только ход без слова.
            if not _desk.rows(1) or not _desk.rows(1)[-1].get("system"):
                product_notices.deliver(_desk, 'birth_silent', agent=_agent_name ,kind='silence')
        return
    if tries >= _BIRTH_TRIES:
        try:
            _write_json(marker, {"state": "gave_up", "tries": tries,
                                 "at": _now().isoformat(timespec="seconds"),
                                 "agent": _agent_name, "owner": _speaker})
        except Exception:
            log.exception("отметка «рождение не состоялось» не записалась")
        log.error("рождение не состоялось за %d попыток — больше не пробую", tries)
        try:
            product_notices.deliver(_desk, 'birth_failed', tries=tries)
        except Exception:
            log.exception("не сказала владельцу о несостоявшемся рождении")
        return
    log.warning("рождение: ход не состоялся (попытка %d из %d) — повторю на "
                "следующем запуске", tries, _BIRTH_TRIES)


_ALARM_EVERY_SEC = 30.0
_ALARM_PER_TICK = 3          # больше трёх ходов подряд без спроса — это уже не будильник
# Предохранитель на деньги владельца. Будильник — первый способ агента ходить БЕЗ
# спроса, и ход по нему стоит столько же, сколько ответ владельцу. Агент, который
# в ходе по будильнику заводит себе новый будильник «на сейчас», получил бы петлю
# на всю ночь; такая петля у этого дерева в истории уже была (руминация 06.07).
# Шесть ходов в час — потолок, за которым это уже не будильник, а петля.
_ALARM_HOUR_CAP = 6
_ALARM_FIRED: list[float] = []


@_frame_pinned
def _alarm_note(task: dict) -> str:
    """Show actual provenance and ask for a decision, not an automatic send."""
    kind = str(task.get("kind") or "")
    goal = str(task.get("goal") or "").strip()
    target = str(task.get("target") or "").strip()
    tasks = getattr(_agent, 'tasks', None)
    if callable(getattr(tasks, 'wake_seed', None)):
        if kind == 'message':
            goal = tasks.message_reassessment_prompt(task)
        return tasks.wake_seed(goal, task)
    # No new templates are injected into a preserved legacy core.
    if kind == "message" and target:
        return (_frame_word('native.runner._alarm_note.2630', 'Сработал твой будильник: намечено сказать «{p0}» — {p1}\nОтправить за тебя продукт не может: если это ещё нужно, скажи это рукой send_message.', p0=f'{target}', p1=f'{goal}'))
    if kind == "email" and target:
        return (_frame_word('native.runner._alarm_note.2634', 'Сработал твой будильник: намечено письмо на {p0} — {p1}\nПродукт писем сам не шлёт: если это ещё нужно, отправь рукой.', p0=f'{target}', p1=f'{goal}'))
    if goal:
        return _frame_word('native.runner._alarm_note.2637', 'Сработал твой будильник. Намечено было вот что: {p0}', p0=f'{goal}')
    return _frame_word('native.runner._alarm_note.2638', 'Сработал твой будильник на это время (чем именно — не записано).')


def _reflection_tick() -> None:
    if owner_stop.paused() or owner_stop.stopped() or _reflection is None or _agent is None or _desk is None or not _brain_ready() or _busy.get('busy'):
        return
    def invoke(pulse_id, goal, *, mailbox_index):
        if owner_stop.paused() or owner_stop.stopped() or _busy.get('busy'):
            return 'deferred'
        import run_context
        import social_pulse
        hourly = social_pulse.HourlyWindow(pulse_id, run_context.new_run_id())
        social_pulse.bind_window(hourly)
        # Exact Praxis self-run: no fabricated user message, no report in the
        # main chat. Its durable run retains reasoning, work and explicit sends.
        run_ids = []
        def opened(run_id):
            run_ids.append(run_id)
            _set_busy(True, run_id)
        try:
            _agent.task_window(goal, hourly=hourly, mailbox_index=mailbox_index,
                               transport='connected' if _bot is not None and _bot.connected() else 'disconnected',
                               on_run=opened)
            if run_ids != [hourly.run_id]:
                return 'failed'
            manager = _agent._runs()
            status = manager.manifest(hourly.run_id).get('status')
            if status == 'done':
                return 'silent'
            # A deliberate wait/block closes the pulse, not the underlying work.
            # Technical pauses must not consume the mailbox.
            if status in ('paused', 'blocked'):
                import hourly_continuity
                for event in manager.iter_events(hourly.run_id, reverse=True, strict=True):
                    if event.get('kind') == 'status_changed':
                        if (event.get('run_id') == hourly.run_id and event.get('from_status') == 'running'
                                and event.get('to_status') == status and hourly_continuity._closure(event)):
                            return 'silent'
                        break
            return 'failed'
        finally:
            _set_busy(False, run_ids[0] if run_ids else '')
    _reflection.tick(invoke)


def _fire_due_tasks() -> None:
    """Адресное срабатывание: claim -> durable run -> погашение намерения."""
    if (owner_stop.paused() or owner_stop.stopped() or _busy.get('busy')
            or _desk is None or _life is None or _alarms is None or not _brain_ready()):
        return
    tasks = _alarms.tasks
    _alarms.reconcile_claims()
    for held in tasks.after_run_holds():
        run_id = str(held.get("after_run") or "")
        if run_id and _agent.run_is_terminal(run_id):
            tasks.clear_after_run(str(held.get("id") or ""))
    if hasattr(tasks, 'admit_forge_result'):
        _alarms.release_focus_waits()
    fired = 0
    for task in tasks.due():
        # An unresolved card does not consume the whole page forever.
        if fired >= _ALARM_PER_TICK or owner_stop.paused() or owner_stop.stopped():
            return
        now_ts = time.time()
        _ALARM_FIRED[:] = [t for t in _ALARM_FIRED if now_ts - t < 3600]
        if len(_ALARM_FIRED) >= _ALARM_HOUR_CAP:
            log.warning("будильники: достигнут прежний часовой предел; намерения ждут")
            return
        if task.get('work_id') or task.get('kind') == 'linked_window':
            try:
                status = 'connected' if _bot is not None and _bot.connected() else 'disconnected'
                fire = _alarms.fire_linked if task.get('kind') == 'linked_window' else _alarms.fire_focus
                if fire(task, transport_status=status):
                    _ALARM_FIRED.append(now_ts)
                    fired += 1
            except Exception:
                log.exception('Focused alarm #%s not handed off', task.get('id'))
            finally:
                _set_busy(False)
            continue
        # Ревью 26.09 (W4 S3): её правило паузы фона — и здесь. «Попроси умерить фон — новый
        # фон не начнёт» держалось только у неё на сервере (`mtproto_runner`); в издании
        # повторяющиеся пробуждения поднимали ход модели и на паузе. Вхождение расписания
        # гасится без хода (сдвигается на следующее); разовое — текущее дело, пауза его не
        # держит, как и у неё.
        if task.get("recur"):
            try:
                import appetite
                hold = appetite.background_hold()
            except Exception:
                hold = None
            if hold:
                log.info("намерение #%s [расписание] пропущено: %s", task.get("id"), hold)
                try:
                    tasks.mark_fired(task["id"])
                except Exception:
                    log.exception("пропуск намерения #%s на паузе фона не записался",
                                  task.get("id"))
                continue

        def invoke(room):
            now = _now()
            import hashlib
            occurrence = str(task.get('when') or task.get('created') or '')
            source_id = f"alarm-{task['id']}-" + hashlib.sha256(occurrence.encode()).hexdigest()[:16]
            note = _alarm_note(task)
            if not transport.is_room(room):
                if _bot is None or str(_bot.owner_id) != room:
                    raise ValueError('Alarm waits for its owner Telegram transport')
                _bot.rooms.record(room,note,outgoing=False,sender='Hélène',source_id=source_id,source='alarm')
                handle_bot(room,sender_override=('Hélène',room),origin_text=note,wake_source=source_id)
                return
            desk = _room(room)
            desk.archive(note, outgoing=False, now=now, sender="Hélène")
            desk.life(note, direction="in", actor="Hélène", source_id=source_id, now=now)
            _turn_in_window(source_id, speaker="Hélène", room=room, origin_text=note,
                            trigger_kind="wake")

        try:
            if _alarms.fire(task, invoke):
                _ALARM_FIRED.append(now_ts)
                fired += 1
        except Exception:
            log.exception("будильник #%s не завершил передачу владения", task.get("id"))


def _forge_maintenance_tick(tree, forge, review) -> None:
    """No conversation/brain gate: owner controls precede new admissions.

    This helper has exactly one background consumer. The selected authored core
    is used as-is; a missing control API produces a receipt, not a stock retrofit.
    """
    from deskd import forge_control
    from localharness import source_update

    def control(task_id, action, *, agent_id="", expected_generation="", host_binding="", reason=""):
        callback = getattr(forge, "control", None)
        if not callable(callback):
            return {"ok": False, "status": "unsupported",
                    "reason": "Selected preserved Forge lacks the owner-control API"}
        if action == "resume" and (owner_stop.stopped() or owner_stop.paused()):
            return {"ok": False, "status": "refused", "reason": "Owner Stop/Pause is active"}
        recovery = {}
        if action == 'prepare_recovery':
            import inspect
            parameters = inspect.signature(callback).parameters
            if not ('host_binding' in parameters and 'reason' in parameters) and not any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                return {'ok': False, 'status': 'unsupported',
                        'reason': 'Selected preserved Forge lacks the custody-recovery API'}
            recovery = {'host_binding': host_binding, 'reason': reason}
        receipt = callback(task_id, action, agent_id=agent_id, expected_generation=expected_generation, **recovery)
        if isinstance(receipt, dict) and "ok" not in receipt:
            receipt = {**receipt, "ok": receipt.get("status") not in {
                "refused", "unknown", "unsupported", "error", "failed"}}
        return receipt

    try:
        forge_control.consume_pending(tree, control)
    except Exception:
        log.exception("Forge control consumer failed; durable intent/claim retained")
    # Observation belongs to the runtime owner, not the viewer or admission.
    # Pause/Stop keep their meanings; this only publishes dated process facts.
    try:
        observe = getattr(forge, 'observe_liveness', None)
        if callable(observe):
            observe()
    except Exception:
        log.exception('Forge process observation unavailable; last facts retained')
    if not owner_stop.stopped() and not owner_stop.paused():
        drain = getattr(forge, "tick_queued", None)
        if callable(drain):
            try:
                drain()
            except Exception:
                log.exception("Forge queued admissions wait for the next maintenance tick")
    if review is None:
        return  # Its startup failure remains explicit; never fall back to a turn.
    if not owner_stop.stopped():
        try:
            review.tick(paused=owner_stop.paused())
        except Exception:
            log.exception("self-review maintenance unavailable; owner controls remain independent")
    try:
        # Unconditional: cancelled/superseded requests need settling even when
        # pending() is false. The coordinator owns durable Stop before teardown.
        source_update.tick(tree, forge, review.service,
                           paused=owner_stop.paused(), stopped=owner_stop.stopped())
    except Exception:
        log.exception("source-update maintenance failed; no ordinary conflict turn fallback")


def _start_forge_maintenance(tree, forge, review, *, interval=0.5):
    """Runner-lifetime maintenance; never start from a view or a model turn."""
    import threading
    stop = threading.Event()

    def maintain():
        while not stop.is_set():
            try:
                _forge_maintenance_tick(tree, forge, review)
            except Exception:
                log.exception("Forge maintenance failed; recorded work retained")
            stop.wait(interval)

    thread = threading.Thread(target=maintain, name="forge-maintenance", daemon=True)
    thread.start()
    return stop, thread


def _desk_ready():
    if (_reflection is None or not _reflection.state()['enabled'] or _restart_wanted[0]
            or _tree is None or not _cases_enabled() or owner_stop.paused() or owner_stop.stopped()):
        return False
    import appetite
    import heartbeat
    if appetite.background_hold() or heartbeat.hour_in(
            heartbeat.local_now().hour, heartbeat.parse_hours(os.getenv('PRAXIS_SLEEP_WINDOW', '4-6'))):
        return False
    if _bot is not None and _bot.has_pending_turn():
        return False
    return not _continuity.pending_input()


def _cases_due() -> None:
    if (not _cases_enabled() or _continuity is None
            or owner_stop.paused() or owner_stop.stopped() or _restart_wanted[0]):
        return
    from localharness import case_delivery, case_dispatch
    try:
        if getattr(_agent.work_cases, 'LINKED_WINDOW_PROTOCOL', None) == 1:
            from localharness import linked_delivery
            linked_delivery.tick(_continuity)
        case_delivery.tick(_continuity)
        if _brain_ready() and case_dispatch.tick(_continuity):
            case_delivery.tick(_continuity)
        elif (getattr(_agent, 'DESK_PROTOCOL', None) == 1 and not _busy.get('busy')
              and _brain_ready()):
            from localharness import desk_dispatch
            desk_dispatch.tick(_continuity)
    finally:
        _set_busy(False)


def _forge_events_due() -> None:
    if owner_stop.paused() or _forge_events is None or not _brain_ready():
        return
    try:
        _forge_events.tick()
    finally:
        _set_busy(False)


def _name_the_owner(owner: str) -> None:
    """Назвать собеседника кадра ИМЕНЕМ ВЛАДЕЛЬЦА, а не «владелец».

    ⚠ В самой свежей части кадра — зоне «СЕЙЧАС» user-сообщения, той единственной
    строке, что отвечает на вопрос «кто передо мной», — стоял литерал
    `frame_layout.py:960: bits.append(own("это владелец"))`. У владельца по имени Иван
    агент на каждом ходе читал «говорит «Иван» … это владелец»: одна строка называла
    собеседника двумя разными людьми, и ни один из них не был владельцем.

    Дерево править нельзя, поэтому подменяем сборщик слота — тем же приёмом, каким
    песочница подменяет `agent.TOOL_IMPL`. Замена точечная: литерал стоит последним
    в слоте, а чужие значения приезжают в кавычках «…», поэтому хвост строки
    ни с чем не спутать.
    """
    if not owner:
        return
    try:
        import frame_layout
        import gutter
    except Exception:
        log.warning("кадр: имя владельца не подставлено — модуль слоя не загрузился",
                    exc_info=True)
        return
    original = getattr(frame_layout, "_speaker", None)
    if original is None or getattr(original, "_helene_owner", ""):
        return
    tails = ("это владелец", "это Егор")  # Also recognize the older authored frame.

    def _speaker(ctx, speaker, snap):
        text, kind = original(ctx, speaker, snap)
        body = str(text)
        for tail in tails:
            if body.endswith(tail):
                text = gutter.Own(body[:-len(tail)] + "это " + owner,
                                  getattr(text, "guest", False))
                break
        return text, kind

    _speaker._helene_owner = owner
    frame_layout._speaker = _speaker
    log.info("кадр: собеседник назван «%s»", owner)


def _announce_git(tree: Path) -> None:
    """Сказать вслух, есть ли обратимость правок, которую обещает кадр дерева."""
    global _ORIENT_EXTRA
    import shutil
    state = _git_state(tree)
    if state["repo"] and state["exe"]:
        log.info("откат правок: git есть (%s), репозиторий в дереве данных есть — "
                 "автокоммит правок и страховочные снимки живы", shutil.which("git"))
        return
    _ORIENT_EXTRA = lambda: _frame_word('native.runner.no_git_orient', _NO_GIT_ORIENT)
    log.warning("откат правок: git %s, репозитория в дереве %s — автокоммита и "
                "автоотката НЕТ (агенту сказано в ориентире кадра)",
                "есть" if state["exe"] else "нет",
                "нет" if not state["repo"] else "есть")


def _sweep_processed(processed: Path, days: int = 14) -> None:
    """Разобранные записки окна старше `days` — удалить.

    ⚠ Каждое сообщение владельца после обработки оставалось отдельным .md
    НАВСЕГДА: ни читателя, ни уборки. За год переписки это десятки тысяч файлов и
    ещё одна полная копия разговора открытым текстом — из-за неё удалить одну
    неудачную реплику (пароль, ключ) было невозможно без сноса всей data/.
    Возраст, а не немедленное удаление: сутки-две это ещё и следствие, по которому
    можно понять, что именно съел упавший ход.
    """
    cutoff = time.time() - max(1, int(days)) * 86400
    removed = 0
    try:
        entries = list(processed.glob('*.md'))
    except OSError:
        return
    for stale in entries:
        try:
            done = Path(str(stale)+'.done')
            if done.is_file() and max(stale.stat().st_mtime, done.stat().st_mtime) < cutoff:
                stale.unlink()
                for suffix in ('.done','.tries','.batch.json','.voice-admitted'):
                    Path(str(stale)+suffix).unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    if removed:
        log.info("уборка: удалено разобранных записок окна: %d", removed)
    _sweep_attachments(processed.parent, days)


def _sweep_attachments(inbox: Path, days: int = 14) -> None:
    """Папки вложений: пустые — сразу, залежавшиеся с файлами — по возрасту.

    Перенос в спул (`move=True`) оставляет пустой каталог `attachments/<stamp>/`, а
    непрочитанное вложение (ход упал, записка не дошла) осталось бы там навсегда —
    это картинка владельца открытым текстом мимо всякой уборки.
    """
    root = inbox / "attachments"
    cutoff = time.time() - max(1, int(days)) * 86400
    removed = 0
    try:
        folders = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return
    pending = set()
    for note in [*inbox.glob('*.md'), *(inbox/'processed').glob('*.md')]:
        if Path(str(note)+'.done').is_file():
            continue
        try:
            _text, attached = _split_attachments(_read_message(note))
        except OSError:
            return  # unreadable unresolved source grants no cleanup authority
        pending.update((inbox/p).resolve().parent for p in attached)
    # A processed message may be the only original for a later (document AND
    # time) return. Keep the bytes even with autonomy off or the owner changed.
    if _continuity is not None and folders:
        # Read the actual inbox's tree, including after a downgrade. Both
        # cores can read TASK.md; only the newer task_ids knows include_cases.
        tree = inbox.parents[2]
        tasks = tree / 'memory/work/tasks'
        try:
            try:
                entries = list(tasks.iterdir())
            except FileNotFoundError:
                entries = []
            for folder in entries:
                wid = folder.name
                if not continuity.is_case_id(_agent, wid):
                    continue
                if all(p.name == '.lock' for p in folder.iterdir()):
                    continue  # a failed reservation, before the first write
                store = _agent.work_store
                card = store.card(wid, base=tree, include_body=False)
                if (not card or card['id'] != wid or card['kind'] != 'continuity'
                        or card['status'] not in store.STATUSES):
                    raise ValueError('case_card_unreadable')
                if card['status'] not in store.TERMINAL:
                    c = card['continuity']
                    for event in (c['event'], c.get('material', {})):
                        for doc in event.get('documents', []):
                            pending.add((tree / doc['path']).resolve().parent)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            log.warning('Attachment cleanup deferred: unreadable work reference')
            return
    for folder in folders:
        try:
            if folder.resolve() in pending:
                continue
            files = list(folder.iterdir())
            if files and folder.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(folder)  # includes generated metadata after all pending references are ruled out
            removed += 1
        except OSError:
            continue
    if removed:
        log.info("уборка: удалено папок вложений окна: %d", removed)


def _read_message(path: Path) -> str:
    return _message_text(_note_bytes(path))


def _note_bytes(path: Path) -> bytes:
    """Байты записки — одним чтением (на Windows файл бывает занят антивирусом: OSError)."""
    return path.read_bytes()


def _message_text(blob: bytes) -> str:
    """Текст записки из её байтов — тех же, что сверены с журналом канала (сервер)."""
    text = blob.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if lines and lines[0].startswith("#"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _computer_state() -> dict | None:
    """Тело руки `computer` как оно есть (body.STATE), без второй правды.

    None — тела в этой сборке нет (прочие POSIX; на Windows и macOS оно есть):
    секции тела в снимке нет вовсе, и окно её не рисует — а не рисует «нет»
    словами.
    """
    try:
        if not body.HAS_BODY:
            return None
        return body.state()
    except Exception:
        return {"enabled": False, "available": False,
                "reason": "модуль тела не ответил — смотри runner.log"}


def _sandbox_state() -> dict:
    """Ограда как она есть — плюс режим, который её и включил.

    Строку про окна (`windows`) пишет сама ограда, а слова для неё берёт у
    тела (`body.windows_truth()`): одна строка на анатомию, настройки и агента.
    До 06.09 тела в поставке не было, и строка честно говорила «водить нечем»;
    теперь она говорит, включил ли тело владелец и подключилось ли оно.
    """
    try:
        import fence
        state = dict(fence.state())
        # Поимённо: какая рука в ограде, какая нет и почему. До 10.09 снимок
        # говорил «shell в AppContainer» и молчал о том, что рядом стоят руки,
        # исполняющие команды мимо неё, — владелец читал молчание как «накрыто
        # всё». Отчёт снимается ЗДЕСЬ, потому что руку `computer` выдаёт
        # `body.install` уже после ограды.
        state["hands"] = fence.hands_report(_agent)
    except Exception:
        state = {"enabled": False, "container": False, "reason": "модуль недоступен",
                 "windows": "окна: спросить не у кого — модуль ограды не загрузился",
                 "hands": [],"display_reason":machine_words.make("fence.unavailable"),"display_windows":machine_words.make("fence.body_unknown")}
    if _mode:
        state["mode"] = _mode.get("name")
        state["mode_title"] = _mode.get("title")
    return state


def _brain_ready() -> bool:
    """Приговор самого дерева: есть ли чем думать. Не «имя модели непусто»."""
    try:
        import llm
        return bool(llm.configured())
    except Exception:
        return False


def _git_state(tree: Path) -> dict:
    """Есть ли на самом деле обратимость правок, которую обещает кадр.

    Дерево говорит агенту (contract.living_documents) «правка автокоммитится в
    git», а привратник правок кода прямо ослаблен словами «у неё есть
    git-автокоммит и автооткат при падении — НЕ будь параноиком». До 06.09 в
    поставке не было ни git.exe, ни репозитория в дереве данных:
    `selfgit.repo_ready()` всегда False, и все снимки — тихий no-op. Теперь
    поставка везёт MinGit (runtime/git, `boot.arm_git`), а `boot.seed_git`
    заводит личный репозиторий агента при рождении дома — и обещание стало
    правдой. Проверка осталась: сборка без git (чужой запуск, снесённая
    папка) обязана сказать это в анатомию и в ориентир кадра (`_orient`).
    """
    # `boot.git_ready`, а не голый `which`: на macOS без Command Line Tools
    # `/usr/bin/git` находится, но это заглушка Apple, и «git есть» над ней —
    # неправда в анатомии и в ориентире кадра.
    return {"repo": (Path(tree) / ".git").exists(),
            "exe": boot.git_ready() is not None}


# Ровно одна копия атомарной записи на весь харнесс: три разошедшиеся копии одной
# функции — тот самый класс, из которого выросла гонка временного имени.
_write_json = transport._write_json


def _settle_mode(cfg: dict, config_path: Path) -> dict:
    """Разложить режим по ручкам ДО того, как их прочтут, и записать его явно.

    Порядок важен: `sandbox.enabled` читает `fence.install`, а `service.session0`
    и `service.firewall` — служба. Режим обязан выставить их раньше, иначе он был
    бы словом на экране над ручками, живущими своей жизнью.

    ⚠ Служба здесь НЕ режим и ручкой режима не управляется (04.09): ставится она
    поверх любой ограды и ограду не снимает. Раскладка трогает ровно ограду и две
    галочки службы — сам факт установки спрашивается у SCM.

    Первый запуск на старом конфиге (режима в файле нет) — это и есть «первое
    сохранение»: миграция выводит режим из того, что в файле уже есть, и
    записывает его словом. Своей неудачей запись продукт не роняет: в памяти
    режим всё равно разложен, а причина названа в логе.
    """
    picture = modes.apply(cfg)
    modes.journal(picture, where=config_path.name)
    if picture.get("needs_write"):
        try:
            written = modes.ensure_written(config_path)
            picture["written"] = written.get("written")
        except Exception:
            log.exception("режим не записался в конфиг (работаю по выведенному)")
    return picture


def _mark_done(processed: Path, name: str, word: str) -> None:
    """Парная метка `.done`: записка разобрана (ход состоялся, пустая, усыновлена)."""
    try:
        (processed / (name + ".done")).write_text(f"{word} {time.time():.0f}\n", encoding="utf-8")
    except OSError:
        log.debug("метка .done не записалась [%s]", name, exc_info=True)
    # «Обработана» — после любого разбора, кроме отказа: и повтор (replayed), и сдавшаяся
    # (gave-up). Иначе записку, у которой агент снял бы `.done`, можно переиграть.
    if _SEALED and not word.startswith("rejected"):
        verdict, why = _seal_claim(processed / name, done=True)
        if verdict is not True:
            log.warning("записка %s: «обработана» в журнал канала не легла (%s)", name, why)


#: Сервер (1.2.5, отчёт Йоны): записку из приёмной принимаем, только если её положил канал —
#: он заносит каждую в свой журнал (deskd/inbox_seal.py) в папке, куда агенту хода нет.
import agents  # noqa: E402  (порт канала по умолчанию)
_SEALED = os.environ.get("HELENE_INBOX_SEALED") == "1"
_CHANNEL_PORT = [agents.DESK_PORT]


#: Отпечатки записок, принятых каналом, до «обработана»: её шлём по отпечатку ПРИНЯТЫХ
#: байтов, а не того, что лежит в processed/ сейчас (папка — агента).
_CLAIMED: dict[str, str] = {}


def _seal_claim(path: Path, done: bool = False,
                blob: "bytes | None" = None) -> "tuple[bool | None, str]":
    """Записку положил канал? -> (True, "") да; (False, почему) нет; (None, почему) канал
    не ответил — записка подождёт. Не сервер (журнала нет) — всегда да.

    `blob` — байты, которые пойдут в ход: сверяются ОНИ, а не повторное чтение файла
    (папка приёмной — агента: между сверкой и чтением он мог бы подменить текст)."""
    if not _SEALED:
        return True, ""
    import hashlib
    import urllib.request
    sha = _CLAIMED.get(path.name) if (done and blob is None) else None
    if sha is None:
        if blob is None:
            try:
                blob = _note_bytes(path)
            except OSError as exc:
                return None, f"записка не читается: {exc}"
        sha = hashlib.sha256(blob).hexdigest()
    body = json.dumps({"name": path.name, "sha": sha, "done": bool(done)}).encode("utf-8")
    request = urllib.request.Request(f"http://127.0.0.1:{_CHANNEL_PORT[0]}/api/inbox/claim",
                                     data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            got = json.loads(answer.read().decode("utf-8"))
    except Exception as exc:  # канал поднимается, перезапускается — не повод отвергать
        return None, f"канал не ответил: {type(exc).__name__}"
    if not got.get("ok"):
        return False, str(got.get("why") or "канал не узнал записку")
    if done:
        _CLAIMED.pop(path.name, None)
    else:
        _CLAIMED[path.name] = sha
    return True, ""


def _reject_note(path: Path, why: str) -> None:
    """Записка не от канала: не ход владельца. В `rejected/` рядом — и строкой в окно."""
    rejected = path.parent / "rejected"
    try:
        rejected.mkdir(exist_ok=True)
        os.replace(path, rejected / path.name)
    except OSError:
        try:
            path.unlink()
        except OSError:
            log.warning("отвергнутая записка %s не убрана", path.name)
    log.warning("записка %s не принята: %s", path.name, why)
    try:
        if _desk is not None:
            _desk.archive(product_notices.legacy(product_notices.recipe('note_rejected',name=path.name,reason=str(why))),outgoing=False,sender='Hélène',system=True,display_notice=product_notices.recipe('note_rejected',name=path.name,reason=str(why)))
    except Exception:
        log.debug("строка об отвергнутой записке в окно не легла", exc_info=True)


def _continue_failed_command(room: str, message: str) -> bool:
    match = re.fullmatch(
        r"(?:продолжай|continue|/continue)(?:\s+(run-[A-Za-z0-9_.-]+))?",
        str(message or "").strip(), flags=re.IGNORECASE)
    if match is None:
        return False
    old_id = match.group(1) or _agent.latest_continuable_failed_run(chat_id=room)
    if not old_id:
        product_notices.deliver(
            _room(STREAM), "resume_refused", reason="no continuable failed run")
        return True
    try:
        report = _agent.continue_failed_run(old_id, actor=f"owner:{room}")
    except Exception as exc:
        product_notices.deliver(
            _room(STREAM), "resume_refused", reason=f"{type(exc).__name__}: {exc}")
        return True
    new_id = str(report.get("run_id") or "")
    values = {"run": new_id, "previous": old_id}
    product_notices.deliver(
        _room(STREAM), "run_continued", **values,
        source_id=f"continue:{old_id}:{new_id}")
    if (_bot is not None and str(getattr(_bot, "owner_id", "") or "") == str(room)
            and botapi.is_telegram_key(str(room))):
        _bot.deliver_text(
            str(room), product_notices.legacy(product_notices.recipe("run_continued", **values)),
            run_id=new_id, delivery_key=f"continue:{old_id}:{new_id}")
    return True


def _handle_note(path: Path, message: str, processed: Path) -> None:
    """Ход по записке окна и метка `.done` ПОСЛЕ него (ревью 25.09, A6 F1).

    Раньше обычный путь метку не ставил вовсе: replay на том же тике переигрывал
    каждую записку второй раз (два хода, два ответа в окно), а после обновления —
    записки прошлых недель. Упавший ход метки не получает: его подберёт replay по
    тому же ingress id (память не дублируется).

    `<stamp>__to__<комната>.md` — адресная записка композера: реплика владельца в
    telegram-комнату или в другую комнату окна (`window-<hex>`); без суффикса —
    комната окна по умолчанию. Штамп записки — ingress id хода.
    """
    if not message:
        _mark_done(processed, path.name, "empty")
        return
    if message.strip() == "/resume":
        # ⚠ 1.4.0: живой семенной стоп — RuntimeError, и прежде он ронял ГЛАВНЫЙ
        # цикл движка: записка /resume в окно стопа убивала агента целиком.
        # Теперь владелец получает записку-ошибку (как снять — словами в ней),
        # движок живёт, а записка помечается разобранной: повторная доставка
        # говорила бы одно и то же три раза, а потом врала бы «не дошла».
        try:
            from deskd import autonomy
            if owner_stop.stopped(): raise RuntimeError('Use explicit native Resume to clear the seed stop first')
            if _tree is None: raise RuntimeError('Дерево агента ещё не настроено; продолжение не подтверждено.')
            answer = autonomy.request(_tree, 'resume', 'window')
            if not answer.get('ok'): raise RuntimeError(answer.get('note') or 'resume refused')
        except RuntimeError as exc:
            log.error("записка /resume не прошла: %s", exc)
            try:
                product_notices.deliver(_room(STREAM), 'resume_refused', reason=str(exc))
            except Exception:
                log.exception("записка-ошибка о непринятом /resume не легла в окно")
            _mark_done(processed, path.name, "resume refused: seed stop wants native Resume")
            return
        _mark_done(processed, path.name, "autonomy resume requested explicitly")
        return
    from deskd import freeze
    if freeze.blocked(_tree,_inbox_target(path.stem),when=path.stat().st_mtime if path.exists() else 0):
        _mark_done(processed,path.name,"room frozen")
        return
    if _continue_failed_command(_inbox_target(path.stem), message):
        _mark_done(processed, path.name, "failed run continued as a new run")
        return
    target = _inbox_target(path.stem)
    message, attached = _split_attachments(message)
    ingress_id = f"note:{path.stem}"
    try:
        if transport.is_room(target):
            handle_desk(message, room=target, attachments=attached,
                        ingress_id=ingress_id, note_path=path)
        else:
            handle_owner_note(target,message,attachments=attached,ingress_id=ingress_id)
    except Exception:
        log.exception("ход окна упал [%s] — записка без .done, replay проверит", target)
        return
    _mark_done(processed, path.name, "done")


def _adopt_stale_processed(processed: Path, older_than_sec: int = 1800) -> int:
    """На старте: записки в processed старше получаса без `.done` — усыновить, не переигрывать.

    Метка `.done` на обычном пути появилась 25.09; у обновившихся установок в
    processed лежат записки прошлых недель без метки, и replay поднял бы по каждой
    полный ход. Свежие (моложе получаса) — настоящие кандидаты на replay после падения.
    """
    cutoff = time.time() - max(60, int(older_than_sec))
    adopted = 0
    try:
        entries = list(processed.glob("*.md"))
    except OSError:
        return 0
    for path in entries:
        try:
            if Path(str(path) + '.batch.json').exists():
                continue  # run-bound input is reconciled by its checkpoint, never by age
            if Path(str(path)+'.voice-admitted').exists():continue
            if path.stat().st_mtime < cutoff and not (processed / (path.name + ".done")).exists():
                if _note_phase(path):
                    continue  # explicitly claimed, not an old unmarked pre-upgrade file
                _mark_done(processed, path.name, "adopted")
                adopted += 1
        except OSError:
            continue
    if adopted:
        log.info("processed: усыновлено старых записок без метки: %d (replay их не тронет)", adopted)
    return adopted


#: Replay processed-записок: проход при старте и раз в полминуты (листинг папки — дёшево),
#: а САМИ ПОВТОРЫ записки — по нарастающей паузе `_REPLAY_BACKOFF_SEC` и не больше трёх
#: (см. `_replay_unclaimed_notes`). Ревью 26.09 (W3 S3): при проходе раз в пять минут
#: первый повтор упавшей записки ждал до пяти минут, а владелец не видел ни ответа, ни
#: плашки — исключение было выше `_turn_in_window`.
_REPLAY_EVERY_SEC = 30.0
_replay_cursor = None
_REPLAY_MAX_TRIES = 3
#: Пауза перед повтором по числу уже сделанных повторов: сразу, через минуту, через пять.
_REPLAY_BACKOFF_SEC = (0.0, 60.0, 300.0)


def _note_tries(processed: Path, name: str) -> int:
    try:
        return int((processed / (name + ".tries")).read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return 0


def _note_last_try(processed: Path, name: str) -> float:
    try:
        return float((processed / (name + ".tries")).read_text(encoding="utf-8").split()[1])
    except (OSError, ValueError, IndexError):
        return 0.0


def _note_gave_up(path: Path, tries: int) -> None:
    """Сдавшаяся записка — вслух, в комнату, куда её писали (ревью 26.09, W3 S3).

    Прежде оставались только `.done` с «gave-up» и строка в логе: сообщение владельца
    пропадало без единого слова. Записка для Telegram-чата пишется окну: владелец
    оставлял её в окне и там же ждёт ответа."""
    target = _inbox_target(path.stem)
    room = target if transport.is_room(target) else STREAM
    stamp = path.stem.split("__", 1)[0]
    try:
        product_notices.deliver(_room(room), 'note_gave_up', name=stamp, tries=tries, path=str(path) ,source_id=f'note-gave-up:{path.stem}')
    except Exception:
        log.exception("плашка о сдавшейся записке не легла [%s]", path.name)


def _note_phase(path: Path) -> str:
    """The two legacy counter fields are unchanged. Retain the source-to-run claim."""
    try:
        fields = Path(str(path) + '.tries').read_bytes().split()
    except FileNotFoundError:
        return ''
    return fields[2].decode('ascii', 'replace') if len(fields) == 3 else ('unknown' if len(fields) > 3 else '')


def _note_tries_bump(processed: Path, name: str, tries: int, at: float | None = None,
                     *, stage: str = '') -> None:
    stamp = time.time() if at is None else float(at)
    if stage:
        # One inbox consumer. Never truncate an earlier claim or start a
        # turn on a failed write.
        from core.file_state import replace_text
        replace_text(processed / (name + '.tries'), f'{int(tries)} {stamp:.0f} {stage}\n')
        return
    try:
        (processed / (name + ".tries")).write_text(f"{int(tries)} {stamp:.0f}\n",
                                                   encoding="utf-8")
    except OSError:
        log.debug("счёт попыток replay не записался [%s]", name, exc_info=True)


def _replay_unclaimed_notes(processed: Path, limit: int = 5,
                            now: float | None = None) -> list[str]:
    """Replay processed-записок, чей ход не дошёл до модели (срез 20.09).

    Записка попадает в processed ДО хода; краш в окне между ними раньше означал
    молчаливую потерю — стартовый цикл processed не возвращал. Здесь: у каждой
    записки без парной `.done`-метки ход повторяется ПО ТОМУ ЖЕ ingress id
    (штампу имени), поэтому память не дублируется. Успешный ход (handle_desk
    вернулся без исключения) ставит `.done`; упавший ждёт следующего прохода (при
    старте и раз в пять минут), но не больше `_REPLAY_MAX_TRIES` раз — потом записка
    помечается сдавшейся. В режиме SQL отказы до допуска в Life не исчерпывают
    попытки хода, а уже допущенный ход не запускается второй раз из inbox.
    Возвращаются имена отыгранных записок.
    """
    global _replay_cursor
    replayed: list[str] = []
    # Фильтр по `.done` — ДО среза: иначе пять старейших разобранных записок
    # закрывали бы дорогу настоящим кандидатам (A6 F1г).
    unclaimed = [path for path in sorted(processed.glob("*.md"))
                 if not (processed / (path.name + ".done")).exists()
                 and not Path(str(path) + '.batch.json').exists()]
    # Five unreadable or unrecognized notes must not indefinitely bury a
    # sixth. Keep the per-tick limit on attempted reads as well as turns.
    candidates, _replay_cursor = queue_scan.page(
        unclaimed, _replay_cursor, max(0, int(limit or 5)), key=lambda path: path)
    for path in candidates:
        if Path(str(path) + '.batch.json').exists():
            # This input belongs to a recorded run, never replay as a new task.
            # Its model-boundary consumer reconciles checkpoint/ack after resume.
            continue
        # ⚠ 1.0.1: попыток не больше _REPLAY_MAX_TRIES. Записка, чей ход падает всякий
        # раз (детерминированная ошибка), переигрывалась бы вечно — а replay звался
        # КАЖДУЮ СЕКУНДУ главного цикла: каждая попытка — полный ход, новый прогон на
        # диске и снимок запроса, иногда вызов модели. Жалоба тестера на Windows «Элен
        # в простое грузит диск» — ровно этот класс. Счёт попыток — файлом рядом, чтобы
        # переживал рестарт; сдавшаяся записка помечается честно и остаётся в processed.
        try:
            blob = _note_bytes(path)
            phase = _note_phase(path)
        except OSError:
            continue          # не прочиталась (занята) — это не попытка хода
        verdict, why = _seal_claim(path, blob=blob)
        if verdict is None:
            continue
        if verdict is False:
            _mark_done(processed, path.name, f"rejected: {why}")
            log.warning("replay записки %s не принят: %s", path.name, why)
            continue
        target = _inbox_target(path.stem)
        store = _dialogue_store() if transport.is_room(target) else None
        if phase.startswith('creating:'):
            # Only a fresh reservation can be released by absence. A partial
            # run directory, unreadable store or an already opened run cannot.
            try:
                if not _agent._runs().creation_absent(phase.partition(':')[2]):
                    log.warning('Window run creation unresolved: %s', path.name)
                    continue
            except (OSError, ValueError, RuntimeError):
                log.exception('Cannot confirm Window run absence: %s', path.name)
                continue
        elif phase == 'started' or phase.startswith('started:'):
            # The turn may already have sent a reply. Close ingress only,
            # never assert a model result and never invoke the model again.
            if store is not None and not store.duplicate(target, f'window:note:{path.stem}:in'):
                log.error('Admitted Window note lacks its Life record: %s', path.name)
                continue
            _mark_done(processed, path.name, f'turn admitted ({phase}); outcome unknown')
            log.warning('Window turn already admitted, not replayed: %s', path.name)
            continue
        elif phase not in ('', 'life', 'ready'):
            log.error('Unknown Window note claim: %s', path.name)
            continue
        message = _message_text(blob)
        if not message:
            _mark_done(processed, path.name, "empty")
            continue
        # ASR readiness/retry is not a model-turn attempt. Never consume its
        # replay allowance or terminalize an unheard note.
        if not _prepare_note_voice(path, message, processed):
            continue
        tries = _note_tries(processed, path.name)
        if tries >= _REPLAY_MAX_TRIES and not (phase == 'life' and store is not None):
            _mark_done(processed, path.name, f"gave-up after {tries} replays")
            log.warning("replay записки %s: %d попыток упали — больше не повторяю",
                        path.name, tries)
            _note_gave_up(path, tries)
            continue
        moment = time.time() if now is None else float(now)
        pause = _REPLAY_BACKOFF_SEC[min(tries, len(_REPLAY_BACKOFF_SEC) - 1)]
        if tries and moment - _note_last_try(processed, path.name) < pause:
            continue
        # Попытка засчитывается, когда ход действительно начинается (ревью 26.09, W3 S3).
        try:
            # A failed admission costs no model attempt. Retain the capped
            # backoff, even across restarts, until storage accepts the note.
            stage = 'ready' if transport.is_room(target) and _continuity is not None else ''
            _note_tries_bump(processed, path.name, tries + 1, at=moment,
                             stage='life' if store is not None else stage)
        except OSError:
            log.exception('Window note could not be claimed: %s', path.name)
            continue
        from deskd import freeze
        if freeze.blocked(_tree,target,when=path.stat().st_mtime):
            _mark_done(processed,path.name,"room frozen")
            continue
        message, attached = _split_attachments(message)
        log.warning("replay записки без хода: %s [%s]", path.name, target)
        try:
            if transport.is_room(target):
                handle_desk(message, room=target, attachments=attached,
                            ingress_id=f"note:{path.stem}",
                            **({'note_path': path} if store is not None or _continuity is not None else {}))
            else:
                handle_owner_note(target, message, attachments=attached,
                                  ingress_id=f"note:{path.stem}")
        except Exception:
            log.exception("replay хода упал [%s] — записка осталась без .done", path.name)
            continue
        _mark_done(processed, path.name, "replayed")
        replayed.append(path.name)
    return replayed


def _agent_code(program: Path, config_path: Path, cfg: dict, default="../../live") -> Path:
    # An external config can have last been saved by a different extraction.
    # The desktop always runs the core accompanying this runner. Server and
    # development installs retain their configured source selection.
    if desktop_layout.portable(program):
        return program / 'tree'
    code = Path(cfg.get('code') or default)
    return code if code.is_absolute() else (config_path.parent / code).resolve()


def _start_window_reader(tree, agent, startup_run_ids):
    import threading
    from localharness import runner_startup
    try:
        # Здесь только структурное восстановление WAL. Модель и доставка
        # продолжаются ниже, отдельным шагом того же последовательного цикла.
        runner_startup.phase(tree, 'recovery')
        held = _forge_events.excluded_runs()
        recovered = agent.recover_durable_state(run_ids=tuple(rid for rid in startup_run_ids if rid not in held))
        if recovered:
            log.warning("восстановлено прерванных ходов: %d", len(recovered))
    except Exception:
        log.exception("восстановление прерванных ходов не прошло (работаю дальше)")

    inbox = tree / "memory" / ".control" / "desk_inbox"
    processed = inbox / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    _sweep_processed(processed)
    _adopt_stale_processed(processed)
    threading.Thread(target=_heartbeat_forever, args=(inbox,), name="heartbeat",
                     daemon=True).start()
    return inbox, processed


def main() -> None:
    global _desk, _desks, _bot, _speaker, _title, _agent_name, _tree, _deliver_unspoken, _mode, _continuity, _alarms, _forge_events, _install_root
    from localharness import runner_startup
    upgrade, pending_update = runner_startup.take_memory_launch()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    # Репетиция обновления (25.09, K): `--check-extensions --data <папка данных>` —
    # манифесты расширений владельца под ЭТИМ движком, без агента, без замка дерева.
    # Отчёт JSON в stdout; код 0 — грузятся все, 2 — хоть одно нет. Зовёт мастер из
    # новой поставки до подмены папок; годится и человеку из терминала.
    parser.add_argument("--check-extensions", action="store_true")
    parser.add_argument("--extension-report", default="")
    parser.add_argument("--data", default="")
    # Версия ПРОГРАММЫ, под которую репетируем: мастер передаёт её из паспорта ПОСТАВКИ
    # (ревью 25.09, A5 F1: паспорт в корне установки — это старая версия, и `requires`
    # сверялся бы не с тем). Без флага — паспорт этого движка (лежит на два уровня выше
    # `app/localharness`), потом уже паспорт рядом с конфигом.
    parser.add_argument("--host-version", default="")
    args = parser.parse_args()
    # A Win32 long-path launch may spell the script with an extended prefix;
    # configuration and runtime identity use the same logical program path.
    program = desktop_layout.Path(__file__).resolve().parents[2]
    if args.check_extensions:
        import contextlib
        import extensions
        if not args.data and not args.config and desktop_layout.portable(program):
            args.config = str(desktop_layout.state(program) / 'helene.json')
        data_dir = Path(args.data or "data")
        passport = (args.host_version.strip()
                    or _read_passport(Path(__file__).resolve().parents[2])
                    or _read_passport(Path(args.config).resolve().parent if args.config else data_dir.parent))
        # 25.09 (ревью V3 F4): та же среда, что при живой загрузке — дерево движка в sys.path
        # (расширение вправе `import memory_life`), иначе совместимое расширение = отказ.
        tree_dir = program / "tree"
        if args.config:
            from essential_backup import load
            config = Path(args.config).resolve()
            configured = load(config)
            if not args.data:
                data_dir = config.parent / (configured.get('tree') or 'data')
            tree_dir = _agent_code(program, config, configured, tree_dir)
        if tree_dir.is_dir():
            sys.path.insert(0, str(tree_dir))
        # Код расширений печатает в stdout что хочет (отладочный print на импорте —
        # обычное дело); отчёт обязан остаться единственным JSON в stdout (A5 F2).
        with contextlib.redirect_stdout(sys.stderr):
            report = extensions.check(data_dir, host_version=passport, config_path=args.config)
        if args.extension_report:
            report_path = Path(args.extension_report)
            temporary = report_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
            temporary.replace(report_path)
        print(json.dumps(report, ensure_ascii=False, indent=1))
        raise SystemExit(0 if report.get("ok") else 2)
    if not args.config:
        parser.error("--config обязателен (кроме --check-extensions)")
    config_path = Path(args.config).resolve()
    os.environ['HELENE_CONFIG'] = str(config_path)
    _install_root = config_path.parent
    # POSIX: SIGTERM — мягкий выход (atexit, замок дерева), и сторож родителя:
    # умерла оболочка — уходим вслед, а не живём сиротой с замком на дереве.
    # На Windows обе строки — no-op: там детей держит job-объект оболочки.
    boot.arm_soft_exit("движок")
    boot.watch_parent("движок")
    # ⚠ ПЕРВЫЙ-ЗАПУСК.md зовёт владельца править helene.json руками, и любая
    # опечатка роняла руннер голым трейсом: оболочка перезапускала его с растущей
    # паузой и говорила «падает раз за разом», не имея чем назвать причину.
    # Код выхода 3 = «конфиг/раскладка», его можно отличить от случайной смерти.
    try:
        cfg = json.loads(boot.read_config_text(config_path))
        if not isinstance(cfg, dict):
            raise ValueError("верхний уровень должен быть объектом {…}")
    except (OSError, ValueError) as exc:
        log.error("helene.json не читается (%s): %s — поправь файл и запусти снова",
                  config_path, exc)
        raise SystemExit(3)

    try:
        _CHANNEL_PORT[0] = int(cfg.get("port") or agents.DESK_PORT)
    except (TypeError, ValueError):
        pass
    try:
        _mode = _settle_mode(cfg, config_path)
    except Exception:
        log.exception("режим не разобрался — иду по ручкам как есть")
        _mode = {}

    tree = Path(os.environ.get("HELENE_TREE") or os.environ.get("PRAXIS_DESK_TREE")
                or cfg.get("tree") or "data")
    if not tree.is_absolute():
        tree = (config_path.parent / tree).resolve()
    _tree = tree
    try:
        # git поставки — в PATH ДО раскладки: seed_git заводит репозиторий агента,
        # а selfgit и _git_state ниже зовут голое `git`.
        git_from = boot.arm_git()
        log.info("git: %s", git_from or "не найден — снимков правок не будет")
        # 1.4.0: сид души — `soul-seed.md` рядом с конфигом (кладёт agents.create;
        # файл НЕ удаляем — это запись о рождении). BOM-толерантно, как конфиг:
        # файл мог пройти через руки владельца.
        soul_seed=boot.initial_soul_seed(config_path,tree)
        # Знания рождения (1.4.1, доктор): skills-seed/ рядом с конфигом. Раннер
        # только переносит — КУДА ложить, знает ensure_layout; неудача чтения
        # не роняет старт (канон без знаний живёт), но говорится aloud.
        skills_seed: dict[str, str] = {}
        skills_dir = config_path.with_name("skills-seed")
        try:
            if skills_dir.is_dir():
                for path in sorted(skills_dir.glob("*.md")):
                    skills_seed[path.name] = path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("знания рождения не читаются (%s): агент родится без них — %s",
                        skills_dir, exc)
            skills_seed = {}
    except boot.LayoutError as exc:
        log.error("папка данных не готова: %s", exc)
        raise SystemExit(3)

    # Замок на ДЕРЕВО — до всего тяжёлого: вторая копия не должна ни рождать
    # агента заново, ни разбирать записки владельца, ни писать в ту же память.
    # `role` — подпись в замке для диагностики. Стояло `cfg["mode"]`, то есть
    # местожительство харнесса ("local"): в замке всегда было одно и то же
    # слово. Режим агента здесь говорит больше — видно, чей замок нашли.
    _role = str(_mode.get("name") or cfg.get("mode") or "окно")
    busy = boot.claim_tree(tree, agent=boot.agent_name(cfg), role=_role)
    if busy:
        # 27.09 (проба владельца, «для всех» со службой): два движка стартуют вместе —
        # службу только что поставили, окно открыл мастер. Замок берёт тот, что
        # быстрее, а через секунды его гасит собственный надзор (порт держит другой).
        # Проигравший раньше выходил кодом 3 («конфиг») — навсегда, и агент оставался
        # без движка. Ждём: копия, которой велено уступить, уступит.
        log.warning("дерево %s занято другой копией (pid %s) — жду до %d с, вдруг уступит",
                    tree, busy.get("pid"), TREE_BUSY_WAIT_SEC)
        waited = 0.0
        while busy and waited < TREE_BUSY_WAIT_SEC:
            time.sleep(2.0)
            waited += 2.0
            busy = boot.claim_tree(tree, agent=boot.agent_name(cfg), role=_role)
        if not busy:
            log.info("дерево освободилось через %.0f с — поднимаюсь", waited)
    if busy:
        _say_tree_is_busy(tree, cfg, busy)
        raise SystemExit(TREE_BUSY_EXIT_CODE)

    # Birth and proposal writes belong to the ONE runner holding this tree.
    from deskd import autonomy as previous_autonomy
    previous_autonomy.preserve_previous_pause(tree)
    runner_startup.phase(tree, 'layout')
    # Formerly layout ran above claim_tree: the losing runner could still seed
    # soul or publish a proposal/decision pointer before it learned it lost.
    try:
        boot.ensure_layout(tree, cfg, soul_seed=soul_seed,
                           skills_seed=skills_seed or None,
                           birth_receipt=config_path.with_name("kit-birth.json"))
    except boot.LayoutError as exc:
        log.error("папка данных не готова: %s", exc)
        raise SystemExit(3)

    code_dir = _agent_code(program, config_path, cfg)
    runtime_root = program if desktop_layout.portable(program) else config_path.parent
    runner_startup.phase(tree, 'code', selected_code=code_dir)
    if not (code_dir / "agent.py").is_file():
        # Дерево — это и есть харнесс. Без него нечего запускать, и подменять её ход
        # своим («кадр-лайт») значило бы держать вторую реализацию продукта.
        log.error("дерева агента нет: %s — движок не поднимется", code_dir)
        raise SystemExit(2)

    owner = cfg.get("owner") or {}
    _speaker = boot.owner_name(cfg)
    _title = str(owner.get("room") or "Hélène")
    _agent_name = boot.agent_name(cfg)
    _deliver_unspoken = bool((cfg.get("agent") or {}).get("deliver_unspoken", True))
    # Ядру — знать, что слово без руки reply доставит граница окна: иначе оно закрывает
    # прогон молчанием до нас, и наши расписки доставки бьют в терминальный прогон
    # (карточка не видела ни слова, ни доставки — 08.09).
    if hasattr(_agent, "BOUNDARY_DELIVERS_UNSPOKEN"):
        _agent.BOUNDARY_DELIVERS_UNSPOKEN = bool(_deliver_unspoken)

    # A damaged owner profile is not a blank profile: project_brain's older
    # best-effort reader could otherwise replace it before the migration sees it.
    try:
        vision_policy.preflight(tree)
    except vision_policy.MigrationError as exc:
        log.error("профиль зрения не тронут: %s", exc)
        raise SystemExit(3) from exc
    # Finish a previous interrupted transaction before the older brain
    # projection has a chance to change its byte-exact recovery snapshot.
    if (tree / "memory" / ".state" / "vision-policy-change.json").exists():
        try:
            vision_policy.migrate(tree, code_dir=code_dir,
                                  read_dotenv=bool(cfg.get("read_dotenv")))
        except (vision_policy.MigrationError, OSError) as exc:
            log.error("незавершённая миграция зрения: %s", exc)
            raise SystemExit(3) from exc
    try:
        import brain_trail
        log.info("%s", brain_trail.project(tree, config_path, cfg,
                 lambda selected_tree, selected_cfg: boot.project_brain(selected_tree, selected_cfg, code_dir=code_dir)))
    except vision_policy.MigrationError as exc:
        # A denied ACL is not a failed *history* write to retry through a
        # second unobserved producer. No model loads until the profile is safe.
        log.error("права конфигурации мозга не подтверждены: %s", exc)
        raise SystemExit(3) from exc
    except Exception:
        log.exception("след мозга на старте не записался — проецирую без него")
        log.info("%s", boot.project_brain(tree, cfg, code_dir=code_dir))
    try:
        vision_policy.migrate(tree, code_dir=code_dir,
                              read_dotenv=bool(cfg.get("read_dotenv")))
    except (vision_policy.MigrationError, OSError) as exc:
        log.error("профиль зрения не применён до загрузки модели: %s", exc)
        raise SystemExit(3) from exc
    # Тело для руки `computer` — ДО импорта дерева: импорт занимает секунды, а
    # тело за них успевает подключиться к мосту. Опция владельца
    # (`computer.enabled`); выключена — только строка в журнал. Токены живут
    # в памяти этого процесса, в среду не кладутся (шапка body.py).
    try:
        body.launch(runtime_root, tree, cfg)
    except Exception:
        log.exception("тело не поднялось — рука окон откажет словами")
    # Голос — ДО импорта дерева: `media_audio` читает `PRAXIS_STT_*` из среды,
    # и переменные, проставленные позже, оно уже не увидит. Нет библиотеки или
    # модели — переменных не ставим вовсе: пусть дерево скажет о голосовом само,
    # а не притворяется глухим над полусобранной коробкой.
    global _voice_state, _voice_config_path, _voice_signature
    _voice_config_path=config_path
    try:
        heard = voice.apply_stt(tree, cfg)
        _voice_signature = _stt_signature()
        _voice_state = {"ready": bool(heard.get("ready")), "why": str(heard.get("why") or "")}
        if heard["ready"]:
            log.info("голос: модель %s (%s)%s", heard["model"],
                     heard["installed"].get("path", "?"),
                     " — " + heard["why"] if heard["why"] else "")
        else:
            log.info("голос: не слышу — %s", heard["why"])
    except Exception:
        log.exception("голос не поднялся — голосовые останутся нерасшифрованными")
    try:
        for key,value in voice.speech_env_for(tree,cfg).items():
            os.environ[key]=value
    except Exception:
        log.exception('синтез не настроен; распознавание речи остаётся независимым')
    agent, memory_life = _load_tree(code_dir, tree, cfg, upgrade=upgrade)
    from localharness import fast_mode
    import importlib
    fast_mode.install(importlib.import_module('llm'), tree)
    # Install lifecycle hooks without loading weights. Agent-owned calls to
    # media_audio.transcribe need the same idle lease as incoming recordings.
    import importlib
    from localharness import whisper_residency
    whisper_residency.install(importlib.import_module('media_audio'))
    owner_stop.configure(tree)
    from localharness import speech_bridge
    speech_bridge.install(agent, tree, config_path, boundary=control_watch, owner=owner_stop,
                          deliver=deliver_speech, failed=speech_failed)
    def edition_panic(reason=""):
        import emergency
        return emergency.request(config_path, via="agent", reason=reason)['note']
    agent.panic = edition_panic
    if isinstance(getattr(agent, "TOOL_IMPL", None), dict):
        agent.TOOL_IMPL["panic"] = edition_panic
    _name_the_owner(_speaker)
    _announce_git(tree)
    _desks = transport.Desks(tree, _speaker, _title, memory_life=memory_life,
                             agent_name=_agent_name)
    _desk = _desks.default
    # The receipt must reach the activity stream before the first owner/image
    # turn, not merely on a periodic maintenance tick thirty seconds later.
    try:
        vision_policy.notice(tree, _desk, _now())
    except (vision_policy.MigrationError, OSError, ValueError) as exc:
        log.error("изменение политики зрения не показано владельцу: %s", exc)
        raise SystemExit(3) from exc
    transport.install(agent, _desks)
    _continuity = continuity.Continuity(
        agent, _desks, config_path,
        lambda run, chat: _set_busy(True, run, chat_id=chat),
        media_sender=deliver_one_media,telegram=lambda:_bot)
    _continuity.desk_ready = _desk_ready
    _continuity.install()
    import turn_inbox
    agent.OWNER_INPUT_DRAIN = _drain_owner_inputs
    agent.MODEL_TRUNCATED_NOTICE = _model_truncated_notice
    import tasks
    import forge
    try:
        _desk_control()
        from localharness.self_review_integration import Integration
        global _self_review
        _self_review = Integration(tree, code_dir, program, forge, config_path, agent).install()
    except Exception:
        log.exception("self-review unavailable; application startup remains independent")
    import perception
    from core import events as core_events
    _alarms = alarm_clock.AlarmClock(_continuity, tasks)
    _alarms.install()
    from reflection import Reflection
    global _reflection
    _reflection = Reflection(tree)
    _reflection.install(agent)
    _forge_events = forge_events.ForgeEvents(_continuity, core_events, forge, perception)
    # Песочница: shell в AppContainer, файловые руки — в папке Hélène, плюс
    # смонтированные владельцем папки (их список ограда перечитывает из
    # `config_path` на ходу — потому он сюда и передаётся). Не вышло — причина в
    # анатомии, продукт работает дальше.
    try:
        import fence
        runner_startup.phase(tree, 'sandbox')
        fence.install(agent, tree, cfg, config_path=config_path, program_root=program)
    except Exception:
        log.exception("песочница не поднялась — руки без ограды")
    # Рука окон — ПОСЛЕ ограды: тело живёт снаружи контейнера, а разрешение
    # владельца (четыре права) перечитывается из того же helene.json на ходу.
    runner_startup.phase(tree, 'services')
    try:
        body.install(agent, tree, cfg, config_path=config_path)
    except Exception:
        log.exception("рука computer не подключена к телу")
    try:
        from localharness import windows_mcp_access
        windows_mcp_access.install(agent, tree, cfg, config_path, program,body_module=body)
    except Exception:
        log.exception("Windows MCP не подключён к сеансу приложения")
    # Рука shell — словами этого компьютера (1.2.3): описание дерева говорит «контейнер,
    # /app», и агент на чистой установке решил, что живёт в Linux.
    try:
        import shell_words
        shell_words.install(agent, tree, runtime_root)
    except Exception:
        log.exception("описание руки shell осталось серверным")
    # Руки серверного издания (host_ctl, server_*, restart_mailbot…) — снимаются (1.2.5):
    # серверного тела и почтового бота у агента на компьютере владельца нет.
    try:
        import edition_tools
        edition_tools.install(agent)
    except Exception:
        log.exception("руки серверного издания остались в наборе")
    # Divergent distribution Markdown is retained, never installed as persona.
    # Only her explicit read/decision after an authored revision resolves it.
    try:
        import kit_proposals
        kit_proposals.install(agent, tree)
    except Exception:
        log.exception("рука review_kit не подключена: предложения остаются непринятыми")
    window_root = os.environ.get('HELENE_WINDOW_ROOT')
    if window_root:
        from localharness import window_preferences
        window_preferences.install(agent, Path(window_root))
    # Имя владельца в текстах дерева: дерево говорит с владельцем, издание — с тем, кого
    # назвал мастер. Правятся только авторские тексты (схемы, указатели, окна,
    # контракты кадра); память и реплики не трогаются.
    try:
        import owner_words
        owner_words.install(agent, cfg)
    except Exception:
        log.exception("тексты дерева остались с именем владельца Праксис")
    # Имя агента — «я» и для свёртки памяти (25.09): memory_life метит его строки [Я]
    # по direction=out, а ограда чужого «я» знает только имена прода. Своё имя агент
    # тоже вправе называть «я» — добавляем его в ограду, иначе «Я — Феофан» читалось бы
    # как чужое «я» и сводка уходила бы в перезаход.
    try:
        import memory_life as _memory_life
        own = boot.agent_name(cfg).strip().casefold()
        if own and isinstance(getattr(_memory_life, "_OWN_NAMES", None), set):
            _memory_life._OWN_NAMES.add(own)
    except Exception:
        log.debug("имя агента не легло в ограду свёртки", exc_info=True)
    # Расширения владельца (25.09, K): свои тулы и крючки из data/extensions/<имя>/ —
    # модули с манифестом и версией API, а не патчи дерева. ПОСЛЕ тела и имён: тул
    # расширения встаёт в тот же список рук, что и штатные, и видит уже собранный
    # агент. Сбой одного — причина в журнал и в снимок, остальное живёт.
    try:
        import extensions
        extensions.install(agent, tree, cfg, host_version=_read_passport(runtime_root))
    except Exception:
        log.exception("расширения не поднялись — агент без своих тулов владельца")
    # Рука брокера — ПОСЛЕ ограды: она закрывает свои файлы обмена от контейнера,
    # а поднят он или нет, решает предыдущий шаг. Без этой руки тексты продукта
    # обещали агенту брокера, которого у него не было.
    try:
        broker.install(agent, tree, cfg)
    except Exception:
        log.exception("рука брокера не выдана — просить права агенту нечем")
    # Обновление на сервере (27.09): план исполнителю снаружи контейнера, «да» — у
    # владельца. Только под serverboot: на Windows и Mac обновляет кнопка окна.
    try:
        updates.install(agent, tree, cfg, owner_spoke=lambda: _owner_words[0])
    except Exception:
        log.exception("рука обновления не выдана")
    # Кто владелец в ходе (1.2.5, баг Дмитрия): дерево узнаёт владельца только по
    # PRAXIS_OWNER_ID, которого у издания нет, и `admit` отказывал всем. Владелец — тот,
    # кто сам говорит в этом ходе; впуск открывает ему и Telegram.
    try:
        import owner_circle
        owner_circle.install_owner_identity(agent, owner_spoke=lambda: _owner_words[0])
        owner_circle.install_admit(agent, tree, telegram_on=lambda: _bot is not None,
                                   owner_configured=lambda: _bot is None or bool(_bot.owner_id))
    except Exception:
        log.exception("владелец в ходе не опознаётся — admit будет отказывать")
    # Смена мозга агентом — строкой следа с его «зачем» (brain_trail, 1.2.5).
    try:
        import brain_trail
        brain_trail.install_switch_hook(agent, tree)
    except Exception:
        log.exception("след switch_brain не подключился")
    owner_stop.configure(tree)
    tg = dict(cfg.get("telegram") or {})
    # Only pre-existing runs belong to structural startup recovery. Transport
    # admission below can create new runs while the startup scan is in flight.
    startup_run_ids=tuple(agent._runs().run_ids())
    _desk_control()  # Ensure the shared deskd package is importable before Telegram starts.
    if pending_update:
        # Prove the actual file reader, but do not admit a turn, a poller or
        # background work before the update can release this runner.
        inbox, processed = _start_window_reader(tree, agent, startup_run_ids)
        runner_startup.finish_memory_launch(pending_update, owner_stop)
    global _status_message
    _status_message = bool(tg.get("status_message", False))
    from localharness import life_storage
    if life_storage.uses_mtproto(tg):
        # Свой аккаунт агента по MTProto: сессия после входа в настройках.
        try:
            import mtproto
            _bot = mtproto.MtprotoTransport(agent, tree, memory_life, cfg)
            owner_stop.configure(tree)
            _bot.autonomy_control = lambda action: __import__('deskd.autonomy',fromlist=['request_and_wait']).request_and_wait(tree, action, 'telegram-owner')
            _bot.owner_control = lambda: __import__('emergency').request(config_path, via="telegram")
            _bot.send_guard = _guard_telegram_send
            _bot.on_incoming = _note_incoming
            _bot.start()
            botapi.install(agent, _desks, _bot)
        except Exception:
            _bot = None
            log.exception("аккаунт Telegram не поднялся — работаю только окном")
    elif str(tg.get("bot_token") or "").strip():
        # Бот — опция: нет токена, нет и попытки. Ошибка старта бота не роняет
        # окно: продукт остаётся рабочим локально, а причина названа в логе.
        try:
            _bot = botapi.BotTransport(agent, tree, memory_life, cfg)
            owner_stop.configure(tree)
            _bot.autonomy_control = lambda action: __import__('deskd.autonomy',fromlist=['request_and_wait']).request_and_wait(tree, action, 'telegram-owner')
            _bot.owner_control = lambda: __import__('emergency').request(config_path, via="telegram")
            _bot.send_guard = _guard_telegram_send
            _bot.on_incoming = _note_incoming
            _bot.start()
            botapi.install(agent, _desks, _bot)
        except Exception:
            _bot = None
            log.exception("Telegram-бот не поднялся — работаю только окном")
    try:
        import llm
        log.info("мозг: %s", "готов" if llm.configured() else "НЕ настроен (нет ключа)")
        # 25.09 (ревью V3 F8): удержания подписки живут в памяти процесса, а quota.json
        # переживал перезапуск — шапка окна врала «исчерпана до …» до самого `until`.
        # На старте память пуста — пусть и файл говорит то же.
        if hasattr(llm, "_write_quota_state"):
            llm._write_quota_state()
    except Exception:
        log.exception("мозг не опросился")
    _write_anatomy(tree, cfg)
    if not pending_update:
        inbox, processed = _start_window_reader(tree, agent, startup_run_ids)
    swept_at = time.time()
    log.info("локальный код агента: дерево данных %s · код %s · транспорты: окно%s",
             tree, code_dir, "" if _bot is None else " + бот @" + _bot.username)
    import threading
    threading.Thread(target=_retention_forever, name="retention", daemon=True).start()
    threading.Thread(target=_keat_care_forever, name="keat-care", daemon=True).start()
    threading.Thread(target=_recall_care_forever, name="recall-care", daemon=True).start()
    threading.Thread(target=_config_watch_forever, args=(config_path, tree, code_dir),
                     name="config-watch", daemon=True).start()
    # Control must run independently: the main loop is inside the model/tool turn.
    import atexit
    import process_scope
    owner_stop.configure(tree)
    process_scope.configure_admission(lambda: not owner_stop.paused())
    import step_control
    exact_control=step_control.start(tree)
    atexit.register(exact_control.close)
    control_stop, _control_thread = control_watch.start(
        tree, agent._runs(), agent.run_manager.NONTERMINAL_STATUSES,
        started=_STARTED_UTC, before_resume=lambda: _bot.discard_pending() if _bot and hasattr(_bot, 'discard_pending') else None)
    atexit.register(control_stop.set)
    from localharness import mail_pilot
    mail_pilot.install(agent, tree, owner_stop, restarting=lambda: _restart_wanted[0])
    speech = getattr(agent, '_application_speech', None)
    if speech is not None and (tree / 'memory/.state/speech-jobs').is_dir():
        try:
            speech.start()
        except (OSError, RuntimeError, ValueError):
            log.exception('Speech queue recovery unavailable')
    forge_stop, _forge_thread = _start_forge_maintenance(tree, forge, _self_review)
    atexit.register(forge_stop.set)
    import refresh_care
    global _refresh_care
    _refresh_care = refresh_care.RefreshCare(
        memory_life, cooldown=refresh_care.refresh_cooldown()).start()
    atexit.register(_refresh_care.stop)
    runner_startup.phase(tree, 'ready', selected_code=code_dir)
    def warm_local_history():
        try:
            import memory_life
            runtime = getattr(memory_life, 'forks_runtime', None)
            if runtime is None or runtime.active() is None:
                memory_life.warm_ingress()
        except Exception:
            log.warning("History prefetch unavailable. Falling back to regular reads.", exc_info=True)
    threading.Thread(target=warm_local_history, name="history-prefetch", daemon=True).start()
    _start_supervisor(tree)
    observing_package = not updates.on_server()
    package = program if (program/'helene-build.json').is_file() else runtime_root
    if observing_package:
        try:
            observing_package = updates.package_notice.observe(tree,package,cfg) is False
        except Exception:
            log.exception('версия пакета не записалась — проверка обновления пока не назначена')
    _warm_voice_models(cfg)
    # Рождение — после того, как всё поднято и квитанция читателя уже пишется:
    # окно видит «думает», а не мёртвый руннер, пока идёт первый ход.
    if not owner_stop.paused():
        _maybe_birth(tree)
    _sleep_seed_once()
    alarms_at = 0.0
    resume_at = 0.0
    replay_at = 0.0          # первый проход replay — на первом же тике после старта
    update_at = 0.0
    sleep_at = time.time()
    from localharness.inbox_wake import InboxWake
    inbox_wake = InboxWake(inbox, notes_only=True)
    atexit.register(inbox_wake.close)
    from localharness import matrix_pilot
    matrix = matrix_pilot.start(sys.modules[__name__], config_path, tree, inbox_wake.notify)
    if matrix is not None:
        atexit.register(matrix.close)
    if _bot is not None or matrix is not None:
        inbox_wake.enable_push()
    if _bot is not None:
        _bot._wake_consumer = inbox_wake.notify
    while True:
        if owner_stop.stopped():
            process_scope.cancel_all()
            sys.exit(owner_stop.OWNER_STOP_EXIT)
        if _restart_wanted[0]:
            # Между ходами: текущий ход дошёл до конца, новый не начат. Дальше — надзор.
            log.warning("перезапуск по просьбе владельца: выхожу кодом %d, надзор поднимет "
                        "движок заново", RESTART_EXIT_CODE)
            _set_busy(False)
            sys.exit(RESTART_EXIT_CODE)
        window_progress = _window_once(inbox, processed)
        # No owner-fold queue: only the current agent may author its memory.
        # 20.09: replay processed-записок, чей ход не дошёл до модели (краш между
        # переносом в processed и ходом). `.done` — по факту завершения handle_desk без
        # исключения; упавшая записка ждёт следующего прохода. ⚠ 1.0.1: проход — при
        # старте и раз в полминуты, а не каждую секунду; повторы записки — по нарастающей
        # паузе и не больше трёх: ежесекундный обход processed и вечный повтор упавшей
        # записки грели диск в простое. Порядок — по имени файла, то есть по времени записи.
        if time.time() - replay_at > _REPLAY_EVERY_SEC:
            replay_at = time.time()
            try:
                _replay_unclaimed_notes(processed)
            except Exception:
                log.exception("восстановление processed-записок не прошло (повтор на следующем "
                              "проходе)")
        try:
            telegram_inputs.tick(sys.modules[__name__])
        except Exception:
            log.exception('Telegram pending-input maintenance retained its work')
        telegram_progress = _telegram_slice()
        if matrix is not None:
            matrix.tick()
        if time.time() - resume_at > 45:
            resume_at = time.time()
            try:
                _resume_due()
            except Exception:
                log.exception("продолжение задач не прошло (повтор на следующем тике)")
        # Часы агента: записка владельца и очередь бота разобраны — теперь его
        # собственные будильники. Порядок не случаен: живое слово владельца
        # вперёд, будильник подождёт полминуты.
        if time.time() - alarms_at > _ALARM_EVERY_SEC:
            alarms_at = time.time()
            try:
                _cases_due()
            except Exception:
                log.exception('Ordinary window work retained until the next pass')
            try:
                _fire_due_tasks()
                _reflection_tick()
            except Exception:
                log.exception("тик будильников упал (продукт работает дальше)")
        try:
            _forge_events_due()
        except Exception:
            log.exception("события Forge ждут следующего тика")
        # Итог обновления на сервере (27.09): исполнитель пишет его ПОСЛЕ проверок, а
        # проверки ждут, что движок уже поднят, — поэтому смотрим не раз на старте, а
        # раз в полминуты.
        if time.time() - update_at > 30:
            update_at = time.time()
            try:
                import owner_context
                owner_context.notice(_tree, _desk, _now())
                vision_policy.notice(_tree, _desk, _now())
            except Exception:
                log.exception("изменение контекста пока не показано владельцу")
            try:
                if observing_package:
                    observing_package = updates.package_notice.observe(tree,package,cfg) is False
                if not observing_package:
                    _update_report_due()
            except Exception:
                log.exception("отчёт об обновлении не прошёл, проверю на следующем тике")
        # Её сон — последним: живое слово, продолжение задач и будильники вперёд.
        if time.time() - sleep_at > _SLEEP_CHECK_SEC:
            sleep_at = time.time()
            try:
                _sleep_due()
            except Exception:
                log.exception("сон не прошёл (повтор при следующей проверке)")
        if time.time() - swept_at > 6 * 3600:
            swept_at = time.time()
            _sweep_processed(processed)
        # A single push can cover a full batch. Give all other turns their
        # usual opportunities above, but only pay the idle wait if idle.
        if not window_progress and not telegram_progress:
            inbox_wake.wait(_POLL_SEC)


if __name__ == "__main__":
    main()
