"""Praxis Forge — persistent coding runtime for PASS 23.

The old workshop exposed good individual hands.  Forge adds the missing control
plane around them: a durable task has an exact place, an isolated working copy
when useful, background processes, independent coding agents, checkpoints and an
evidence trail.  It deliberately does not decide *whether* Praxis is allowed to
code something.  A task root is an address and a concurrency boundary; any
directory visible to the runtime can be selected as another task root.

This module never calls a model.  ``forge_worker.py`` is the separate cognitive
process; ``forge_process.py`` supervises long-running commands.  Keeping those
processes out-of-line means a Telegram turn can start several jobs/agents and
continue instead of blocking on them.
"""

from __future__ import annotations
import frame_language

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, ExitStack
from collections import deque
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

import forge_intelligence
import forge_finish
import forge_learning
import forge_swarm
import forge_mesh_runtime
import forge_mesh
import body_client
import computer_memory
import hands
import tool_report
import serverd_client
import selfdev
from process_liveness import is_process_alive
from forge_tools import delegate_pages_enabled


log = logging.getLogger("praxis-forge")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
REPO = Path(__file__).resolve().parent
STATE_DIR = BASE / "memory" / ".forge"
TASKS_DIR = STATE_DIR / "tasks"
_RUNNERS: dict[int, subprocess.Popen] = {}  # reap local children; durable state itself remains on disk

SELF_REVIEW_API = 1
SOURCE_UPDATE_API = 1
DEFAULT_WORKERS = None  # optional task ceiling; process admission also checks available RAM

_SKIP_DIRS = {
    ".git", ".venv", "__pycache__", "node_modules", "target", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".vectors",
}
_LANG = {
    ".py": "Python", ".rs": "Rust", ".js": "JavaScript", ".ts": "TypeScript",
    ".tsx": "TypeScript/React", ".jsx": "JavaScript/React", ".go": "Go",
    ".java": "Java", ".kt": "Kotlin", ".cs": "C#", ".cpp": "C++", ".c": "C",
    ".h": "C/C++", ".html": "HTML", ".css": "CSS", ".sql": "SQL",
}


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _atomic_json(path: Path, data: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # A process can publish its command result while another thread stops the
    # same unit. Each write needs its own exclusively created staging file.
    fd, name = tempfile.mkstemp(prefix=path.name + f".{os.getpid()}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        # Windows readers can briefly hold a non-delete-sharing handle.
        for attempt in range(21):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 20:
                    raise
                time.sleep(.01)
    finally:
        tmp.unlink(missing_ok=True)


def _proc_started_at(pid: int) -> str:
    """Метка рождения процесса — то, чего НЕ переживает перезапуск. '' — не прочитал.

    Берём 22-е поле /proc/<pid>/stat (starttime в тиках с загрузки). Два разных процесса
    с одним номером почти наверняка родились в разные тики, а после рестарта контейнера —
    гарантированно."""
    try:
        if not sys.platform.startswith('linux'):
            from hand_transport import process_pin
            with process_pin(pid) as (_, birth, live):
                return 'native:' + repr(birth) if live() else ''
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
        return raw.rsplit(")", 1)[1].split()[19]
    except Exception:
        return ""


def _owner_alive(pid: int, started_at: str = "") -> bool:
    """Жив ли ИМЕННО тот процесс, что взял замок.

    ⚠ 26.07. Раньше здесь спрашивалось только «существует ли такой номер». В контейнере
    номера маленькие и переиспользуются сразу: после перезапуска praxis новый python занял
    PID 10 — тот самый, что держал замок задачи hcode-f12f3f11 и умер вместе со старым
    процессом. Мертвец стал выглядеть живым НАВСЕГДА, и она честно ждала его: каждое
    пробуждение видело «busy» и назначало следующее. Номер процесса не доказывает
    тождества; метка рождения — доказывает."""
    if not is_process_alive(pid):
        return False
    if not started_at:
        return True          # старый формат токена: судим по номеру, как раньше
    current = _proc_started_at(pid)
    return not current or current == started_at


def _env_sec(name: str, default: float, scale: float = 1.0) -> float:
    """Срок из окружения — без права уронить импорт и без права переписать ноль.

    ⚠ forge импортируется из agent, agent — из раннера. Голый float(os.getenv(...))
    означает: одна опечатка в .deploy.env («=20m») → ImportError → контейнер не
    поднимается вовсе, и объяснить это будет некому. _backfill_sec() ниже осторожен —
    здесь должно быть так же. Непонятное значение = дефолт + громкая строка в лог.

    ⚠ 27.07, находка ревью. Здесь стоял `max(1.0, ...)`, и он врал ровно там, где
    цена ошибки максимальна. В этом доме 0 значит ВЫКЛЮЧЕНО: `agent.py` держит
    `if TOOL_CEILING_SEC <= 0` = потолка руки нет, `core/subagents.overdue_minutes` —
    «0 = выключен». Пол в одну секунду превращал «выключи этот порог» в «поставь его
    в одну секунду»: `PRAXIS_FORGE_LOCK_IDLE_SEC=0` сносил бы замок любого, кто
    молчит секунду (самая разрушительная настройка вместо выключения), а
    `PRAXIS_TOOL_CEILING_SEC=0` — штатный способ СНЯТЬ потолок — заставлял
    `_remote_run_deadline` резать её срок и ссылаться в тексте на несуществующий
    предел в одну секунду. Поэтому: ноль (и меньше) отдаём нулём и говорим об этом в
    лог, положительное берём как есть без клампа. Молча менять названное оператором
    число нельзя — это то же молчаливое ограничение, только с другой стороны."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return float(default) * scale
    try:
        value = float(str(raw).strip())
    except ValueError:
        log.warning("%s=%r не разобрался как число секунд — беру %s", name, raw,
                    float(default) * scale)
        return float(default) * scale
    if value <= 0:
        log.warning("%s=%r — этот предел ВЫКЛЮЧЕН (0 и меньше = «не применять»)", name, raw)
        return 0.0
    return value * scale


# Порог БЕЗДЕЙСТВИЯ замка мутации (не длительности работы!) — см. _mutation_lock.
# 0 = порога нет: живого держателя не снимаем вовсе, только доказанно мёртвого.
LOCK_IDLE_ABANDONED_SEC = _env_sec("PRAXIS_FORGE_LOCK_IDLE_SEC", 300.0)
# Свой порог у замков, тождество которых доказать НЕЧЕМ: токен старого образца
# (`pid:uuid`, писался до 27.07) и файл, который не прочитался вовсе. Он короче: за
# таким токеном может не стоять никого, а короткая транзакция мутации 2 минут не живёт.
#
# ⚠ 27.07, находка верификации. Число 120 было вшито литералом в трёх местах, а текст
# отказа называл ей 300 (LOCK_IDLE_ABANDONED_SEC) — на легаси-замке она читала срок,
# который к этому замку не применялся, и не могла понять, почему её замок сняли раньше
# обещанного. На проде такие токены есть. Теперь число одно и то же в решении и в
# объяснении, и в тексте прямо сказано, что оно СВОЁ.
LOCK_LEGACY_IDLE_SEC = 120.0
_LOCK_BREAK_GUARD_SEC = 30.0    # сам гард сноса живёт миллисекунды; старше — мусор


def _break_stale_lock(path: Path, victim: str | None) -> bool:
    """Снять брошенный замок так, чтобы двое ждущих не снесли ЧУЖОЙ свежий.

    ⚠ Здесь стоял безусловный unlink. Двое ждущих на одной задаче давали
    A.unlink → A.open → A′.unlink (уже СВЕЖИЙ замок A!) → A′.open: обе стороны
    «держат» одну задачу и мутируют её одновременно — ровно то, ради чего замок и есть.
    Поэтому снос идёт под одноразовым гардом (O_EXCL, снимающий ровно один) и только
    если содержимое замка ТО ЖЕ, что мы судили. -> удалось ли снять."""
    guard = path.with_name(path.name + ".break")
    try:
        os.close(os.open(str(guard), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        try:
            if time.time() - guard.stat().st_mtime > _LOCK_BREAK_GUARD_SEC:
                guard.unlink()
        except OSError:
            pass
        return False
    except OSError:
        return False
    try:
        try:
            current: str | None = path.read_text(encoding="utf-8")
        except OSError:
            current = None
        if victim is not None:
            if current != victim:
                return False           # замок сменился, пока мы решали — судим заново
        else:
            # токен не прочитался — судим по возрасту, но ПОВТОРНО и уже под гардом
            try:
                if time.time() - path.stat().st_mtime <= LOCK_LEGACY_IDLE_SEC:
                    return False
            except OSError:
                return False
        path.unlink()
        return True
    except OSError:
        return False
    finally:
        try:
            guard.unlink()
        except OSError:
            pass


@contextmanager
def _mutation_lock(task_id: str, timeout: float = 60.0, *, create_task_dir: bool = True):
    import forge_roots
    with frame_language.pin():
        task = get(task_id) or {}
        with forge_roots.task_transaction(task, STATE_DIR, timeout):
            with _task_mutation_lock(task_id, timeout, create_task_dir=create_task_dir) as beat:
                yield beat


@contextmanager
def _task_mutation_lock(task_id: str, timeout: float = 60.0, *, create_task_dir: bool = True):
    """Cross-process task mutex for edits/checkpoints/integration.

    Agents still think and run in parallel.  Only the short mutation transaction is
    serialized, which turns concurrent work into an explicit hash conflict instead of
    last-writer-wins corruption.

    ⚠ 26.07, второй лок-аут подряд. Потолок руки (agent.TOOL_CEILING_SEC, 600с)
    отпускает ХОД, но поток Python убить нельзя: брошенный поток остаётся висеть в том
    же ЖИВОМ процессе и уносит замок. Проверка тождества честно отвечала «держатель
    жив», и лок-аут выглядел законным. Ни flock (ядро не снимет замок живого), ни порог
    по возрасту ЗАХВАТА (легальный finish держал 1566с и завершился корректно) этого не
    лечат.
    Лечит то, что мерится: БЕЗДЕЙСТВИЕ. Держатель бьётся (`beat`) из САМОГО рабочего
    потока между шагами транзакции — повисший поток биться перестаёт, работающий не
    задет, какой бы длинной ни была работа. Вотчдог отдельным потоком не годится: он
    исправно бился бы за покойника.
    Долгий шаг, известный заранее (тесты предложения — до PRAXIS_PROPOSAL_TEST_TIMEOUT),
    объявляется заранее: beat(lease_sec) ставит метку в будущее — «не жди меня раньше».
    -> контекст отдаёт beat(lease_sec=0.0).
    """
    with frame_language.pin():
        path = _task_dir(task_id) / ".mutation.lock"
        if create_task_dir:
            path.parent.mkdir(parents=True, exist_ok=True)
        token = f"{os.getpid()}:{_proc_started_at(os.getpid())}:{uuid.uuid4().hex}"
        deadline = time.monotonic() + max(.1, float(timeout))
        owner_pid, idle_sec, legacy = 0, 0.0, False
        while True:
            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(token)
                break
            except PermissionError as exc:
                # Windows can report a delete-pending/sharing race instead of EEXIST.
                # Retry only within the existing acquisition deadline; never remove
                # an unreadable lock or reinterpret access denial as a dead owner.
                if os.name != "nt":
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(frame_language.text('forge.lifecycle.49', v1=f'{task_id}')) from exc
                time.sleep(.03)
            except FileExistsError:
                stale, raw, why, legacy = False, None, "", False
                try:
                    raw = path.read_text(encoding="utf-8")
                    parts = raw.split(":")
                    owner_pid = int(parts[0])
                    idle_sec = time.time() - path.stat().st_mtime
                    if len(parts) >= 3:
                        # Native stamps are "native:<seconds>". The PID and
                        # nonce are the outer fields, all inner fields form
                        # the original birth stamp (also accepts Linux ticks).
                        if not _owner_alive(owner_pid, ":".join(parts[1:-1])):
                            stale, why = True, "держатель мёртв"
                        elif LOCK_IDLE_ABANDONED_SEC > 0 and idle_sec > LOCK_IDLE_ABANDONED_SEC:
                            stale, why = True, (f"держатель жив, но не подаёт признаков "
                                                f"{idle_sec:.0f}с (порог {LOCK_IDLE_ABANDONED_SEC:.0f}с)")
                    else:
                        # Токен старого образца (pid:uuid) — тождества не доказывает, а после
                        # рестарта номер могли переиспользовать. Молчит дольше своего порога —
                        # считаем брошенным: короткая транзакция мутации столько не живёт.
                        legacy = True
                        if not _owner_alive(owner_pid):
                            stale, why = True, "держатель мёртв (номер свободен)"
                        elif idle_sec > LOCK_LEGACY_IDLE_SEC:
                            stale, why = True, (f"токен без метки рождения, молчит {idle_sec:.0f}с "
                                                f"(его порог {LOCK_LEGACY_IDLE_SEC:.0f}с)")
                except Exception:
                    legacy = True
                    try:
                        stale = time.time() - path.stat().st_mtime > LOCK_LEGACY_IDLE_SEC
                        why = ("токен замка не прочитался, файл старше "
                               f"{LOCK_LEGACY_IDLE_SEC:.0f}с")
                    except OSError:
                        stale, why = True, "замок исчез"
                if stale and _break_stale_lock(path, raw):
                    log.warning("task %s: снимаю брошенный замок мутации (%s)", task_id, why)
                    continue
                if time.monotonic() >= deadline:
                    # Текст обязан называть тот порог, который применён К ЭТОМУ замку: у
                    # легаси-токена он свой (см. LOCK_LEGACY_IDLE_SEC) и раньше она читала
                    # здесь чужие 300с при реальных 120.
                    if legacy:
                        rule = (frame_language.text('forge.lifecycle.56', v1=f'{LOCK_LEGACY_IDLE_SEC:.0f}', v3=f'{LOCK_IDLE_ABANDONED_SEC:.0f}'))
                    elif LOCK_IDLE_ABANDONED_SEC > 0:
                        rule = (frame_language.text('forge.lifecycle.57', v1=f'{LOCK_IDLE_ABANDONED_SEC:.0f}'))
                    else:
                        rule = (frame_language.text('forge.lifecycle.58'))
                    # Отрицательная «тишина» — это не молчание, а объявленный заранее долгий
                    # шаг (лизинг ставит метку в будущее). Печатать «молчит -235с» значило бы
                    # выдавать работающую руку за замолчавшую.
                    state = (frame_language.text('forge.lifecycle.59', v1=f'{idle_sec:.0f}') if idle_sec >= 0 else
                             frame_language.text('forge.lifecycle.60', v1=f'{-idle_sec:.0f}'))
                    raise TimeoutError(
                        frame_language.text('forge.lifecycle.61', v1=f'{task_id}', v3=f'{owner_pid}', v5=f'{state}', v7=f'{rule}'))
                time.sleep(.03)

        def beat(lease_sec: float = 0.0) -> None:
            """«Я жива и работаю» — отметка от самого рабочего потока. lease_sec>0 —
        честно объявленный долгий шаг (метка ставится в будущее)."""
            try:
                stamp = time.time() + max(0.0, float(lease_sec))
                os.utime(path, (stamp, stamp))
            except OSError:
                pass

        try:
            yield beat
        finally:
            # Contenders read the owner token. Windows may briefly refuse deletion
            # while that reader is open. Ignoring release strands a live-PID lock.
            # Recheck our token on EVERY retry; never unlink a successor's lock.
            for attempt in range(21):
                try:
                    if path.read_text(encoding="utf-8") == token:
                        path.unlink()
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 20:
                        log.error("task %s: mutation lock release unconfirmed", task_id, exc_info=True)
                        break
                    time.sleep(.01)
                except OSError:
                    break


# Из чего складывается объявленный лизинг — чтобы его можно было пересчитать, а не
# поверить на слово. Один шаг = сам вызов + столько же на ОДИН повтор тем же rid
# (`serverd_client.call`: `if result.get("code") in {"transport","eof"}` — ровно один) +
# запас на всё, что вокруг вызова: connect, разбор кадра, запись события, sleep(.05).
_LEASE_ATTEMPTS = 2
_LEASE_SLACK_SEC = 60.0
# Самое длинное ЗАКОННОЕ удержание замка, которое мы вообще измерили: прод 26.07,
# finish host-задачи hcode-f12f3f11, 20:35:46.5 → 21:01:53.5. Нужно там, где чужой срок
# прочитать нечем: меньшее число было бы догадкой, снимающей замок у живой работы.
_LEGAL_HOLD_MEASURED_SEC = 1566.5
# Тело (body_client) своих сроков модулем не публикует; самая длинная связка внутри
# ОДНОГО его шага — checkpoint: `git add -A` (120с) + `git commit` (180с) = 300с.
_WINDOWS_STEP_CEILING_SEC = 600.0


def _remote_step_lease(task: dict | None) -> float:
    """Сколько тишины ЗАКОННА для ОДНОГО удалённого шага по этой задаче.

    ⚠ 27.07, находка ревью на мою же правку. Порог бездействия я завёл, чтобы повисший
    поток не запирал задачу навсегда, — и тем самым завёл новую дыру: живого держателя
    теперь СНОСЯТ, если он молчит 300с. А один `workspace.edit`/`workspace.checkpoint`
    по host-задаче — это ОДИН вызов, разбить его на удары нечем: клиент честно ждёт
    длинный ярус serverd, а на `code=transport` повторяет тем же rid, то есть до двух
    ярусов. 26.07 `workspace.inspect` по /tmp отвечал 14.5 минуты при норме в секунды —
    столько молчания законно. Без объявленного лизинга второй вызывающий вошёл бы под
    работающим первым (проверено пробой: перекрытие True), и две транзакции пошли бы по
    одной задаче — ровно та порча, ради которой замок и существует.
    Поэтому долгий шаг объявляется ЗАРАНЕЕ, а не оправдывается задним числом.

    ⚠ 27.07, вторая поправка (верификация: «запас тонкий»). Лизинг считается от ФАКТИЧЕСКИХ
    сроков того, кто их назначает, и его можно пересчитать вручную:
      host    = 540×2 + 60 = 1140с лизинга; порог бездействия добавляет 300 → законная
                тишина одного шага 1440с при физическом потолке шага 1080с (клиент не ждёт
                дольше своего длинного яруса даже с повтором) — запас 360с;
      windows = 600×2 + 60 = 1260с (+300) при связке ≈300с внутри шага;
      self    = 240с (+300) при сумме git-сроков внутри *_unlocked ≈150с.
    Догадок здесь больше нет: где чужого числа не видно (старый serverd_client без
    LONG_TIMEOUT_SEC, body_client без своей константы), это сказано вслух, а не спрятано
    в `getattr(..., дефолт)` — прежний `getattr(body_client, "EXEC_TIMEOUT_SEC", 600)`
    попадал в дефолт ВСЕГДА: такой константы у тела нет вовсе."""
    scope = str((task or {}).get("scope") or "self")
    if scope == "host":
        long_sec = float(getattr(serverd_client, "LONG_TIMEOUT_SEC", 0.0) or 0.0)
        if long_sec <= 0:
            # Старый клиент своего срока не называет. Тогда мы не ЗНАЕМ, сколько молчания
            # законно (у прежнего клиента дефолт был 3600с на вызов), и любое меньшее
            # число сняло бы замок из-под живой работы. Берём самое длинное измеренное
            # законное удержание и говорим в лог, что это оценка, а не его срок.
            log.warning("serverd_client не называет LONG_TIMEOUT_SEC — лизинг долгого шага "
                        "беру по самому длинному ИЗМЕРЕННОМУ законному удержанию (%.0fс); "
                        "это оценка, а не срок клиента", _LEGAL_HOLD_MEASURED_SEC)
            return _LEGAL_HOLD_MEASURED_SEC + _LEASE_SLACK_SEC
        return long_sec * _LEASE_ATTEMPTS + _LEASE_SLACK_SEC
    if scope == "windows":
        return _WINDOWS_STEP_CEILING_SEC * _LEASE_ATTEMPTS + _LEASE_SLACK_SEC
    return 240.0        # свой путь: сумма git-таймаутов внутри *_unlocked (30+60+запас)


# Сколько вызовов git успевает сделать selfdev.submit по своему длинному пути, каждый —
# до selfdev.GIT_TIMEOUT: 5 до тестов (add -A, commit, diff --name-only, diff, diff --stat),
# 3 в diff_text для иммунитета (add -A, merge-base, diff) и 7 в apply (status --porcelain,
# add -A, commit, merge --no-ff, worktree remove, worktree prune, branch -D).
_SUBMIT_GIT_CALLS = 15
# `immune.review` идёт в модель (llm.chat), и своего названного срока у неё нет — это
# единственное слагаемое, взятое не из чужой константы. Поэтому оно стоит здесь отдельной
# строкой, а не растворено в «+300».
_SUBMIT_REVIEW_SEC = 300.0


def _submit_lease() -> float:
    """Сколько молчания законно у submit — по срокам самого submit, а не на глаз.

    ⚠ 27.07. Здесь стояло `TEST_TIMEOUT + 300` = 900с, и вместе с порогом бездействия это
    давало 1200с законной тишины. А физический потолок шага: тесты 600 + 15 вызовов git по
    60 + ревью иммунитета моделью ≈ 1500с и выше — то есть замок мог быть снят из-под
    ЖИВОГО submit ровно на самом дорогом шаге (мёрж её собственного кода). Считаем по
    названным чужим срокам: 600 + 900 + 300 = 1800с."""
    tests = float(getattr(selfdev, "TEST_TIMEOUT", 600) or 600)
    git_sec = float(getattr(selfdev, "GIT_TIMEOUT", 60) or 60)
    return tests + _SUBMIT_GIT_CALLS * git_sec + _SUBMIT_REVIEW_SEC


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _task_dir(task_id: str) -> Path:
    return TASKS_DIR / str(task_id or "").strip()


def _task_file(task_id: str) -> Path:
    return _task_dir(task_id) / "task.json"


def get(task_id: str) -> dict | None:
    data = _read_json(_task_file(task_id))
    return data if isinstance(data, dict) else None


def _save_task(task: dict) -> None:
    from core.file_state import locked
    with locked(_task_dir(task['id']) / '.card.lock'):
        _replace_task(task)


def _replace_task(task):
    task["updated"] = _now()
    _atomic_json(_task_file(task["id"]), task)


def _event(task_id: str, kind: str, **data: Any) -> None:
    row = {"at": _now(), "kind": kind, **data}
    path = _task_dir(task_id) / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    if kind != "task_lost":
        _revive_if_lost(task_id)


@frame_language.pinned
def _revive_if_lost(task_id: str) -> None:
    """Ярлык «потеряна из виду» снимается сам, как только она снова работает по задаче.

    Жнец (reconcile_lost_tasks) ставит lost, чтобы её брошенное намерение не пропало
    молча; но если она вернулась и делает по задаче хоть один ход, задача жива, и
    оставленный ярлык врал бы дальше — в списке задач и в блоке состояния."""
    try:
        task = get(task_id)
        if not isinstance(task, dict) or task.get("status") != "lost":
            return
        from core.file_state import locked
        with locked(_task_dir(task_id) / '.card.lock'):
            task = get(task_id)
            if not task or task.get('status') != 'lost' or task.get('finish_pending'):
                return
            task['status'] = 'active'
            task['lost_reason'] = ''
            _replace_task(task)
        _event(task_id, "task_reopened",
               summary=frame_language.text('forge.lifecycle.62'))
    except Exception:
        log.debug("revive %s не отработал", task_id, exc_info=True)


def _events(task_id: str, limit: int = 20) -> list[dict]:
    path = _task_dir(task_id) / "events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                out.append(row)
        except json.JSONDecodeError:
            pass
    return out


def _run(argv: list[str], *, cwd: Path | None = None, timeout: int = 30,
         input_text: str | None = None, pass_fds=None) -> subprocess.CompletedProcess:
    # Пайпы БАЙТАМИ, а не text=True: текстовый stdin на Windows молча переводит
    # LF в CRLF (TextIOWrapper без newline), и патч приезжал в git apply с CRLF
    # против LF-файлов — «patch does not apply». На POSIX поведение байт-в-байт
    # прежнее; нормализация CRLF на чтении повторяет text-режим.
    data = input_text.encode("utf-8") if input_text is not None else None
    if pass_fds is not None and os.name == 'nt' and any(
            verb in argv for verb in ('merge', 'merge-tree', 'commit', 'add', 'worktree', 'branch')):
        raw = forge_finish.windows_git(argv, timeout)
    else:
        kwargs = {'pass_fds': pass_fds} if pass_fds else {}
        raw = subprocess.run(argv, cwd=str(cwd) if cwd else None, input=data,
                             capture_output=True, timeout=timeout, **kwargs)
    _crlf, _lf = chr(13) + chr(10), chr(10)
    def _text(blob):
        return (blob or b"").decode("utf-8", "replace").replace(_crlf, _lf)
    return subprocess.CompletedProcess(raw.args, raw.returncode,
                                       _text(raw.stdout), _text(raw.stderr))


def _git_root(path: Path) -> Path | None:
    try:
        r = _run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], timeout=10)
    except Exception:
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return Path(r.stdout.strip()).resolve()
    except OSError:
        return None


@frame_language.pinned
def _worktree_would_miss(git: Path, subdir: Path) -> str:
    """Пусто, если `<subdir>` будет в чекауте HEAD; иначе — честная причина, почему нет.

    ⚠ 28.07, корень двух смертей за сутки. `git worktree add` делает чекаут HEAD, и в нём
    лежит РОВНО то, что закоммичено. Источник внутри `workspace/` (строка 31 .gitignore,
    0 файлов в индексе) в чекаут не попадает никогда — а `start` всё равно назначал корнем
    `<worktree>/<subdir>` и сохранял задачу как `active`. Задача рождалась с мёртвым
    адресом: первый же шаг получал «корень задачи пропал», и цена ошибки падала на
    Праксис — она разбиралась с несуществующей пропажей вместо того, чтобы работать.
    Проверено на code-c280f6e7 (28.07 11:01) и code-f758ea57 (28.07 00:39)."""
    rel = subdir.as_posix()
    if rel in {"", "."}:
        return ""
    try:
        r = _run(["git", "-C", str(git), "ls-files", "--error-unmatch", "--", rel], timeout=15)
        if r.returncode == 0 and (r.stdout or "").strip():
            return ""
        ignored = _run(["git", "-C", str(git), "check-ignore", "-q", "--", rel], timeout=15)
    except Exception as exc:  # git не ответил — не выдумываем ни «можно», ни «нельзя»
        return (frame_language.text('forge.overview.2', v1=f'{git}', v3=f'{type(exc).__name__}', v5=f'{exc}'))
    if ignored.returncode == 0:
        return (frame_language.text('forge.overview.1', v1=f'{rel}', v3=f'{git}'))
    return (frame_language.text('forge.overview.0', v1=f'{git}', v3=f'{rel}'))


def _git_text(root: Path, *args: str, timeout: int = 30) -> str:
    try:
        r = _run(["git", "-C", str(root), *args], timeout=timeout)
    except Exception as exc:
        return f"[git: {type(exc).__name__}: {exc}]"
    text = ((r.stdout or "") + (r.stderr or "")).strip()
    return text if r.returncode == 0 else f"[git exit {r.returncode}] {text[:1000]}"


@frame_language.pinned
def _resolve_target(target: str) -> tuple[Path | None, str]:
    raw = str(target or "self").strip()
    if raw.lower() in {"self", "praxis", "."}:
        return REPO.resolve(), "self"
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = BASE / p
    try:
        p = p.resolve()
    except OSError as exc:
        return None, frame_language.text('forge.io.0', v1=f'{exc}')
    if not p.is_dir():
        return None, frame_language.text('forge.io.1', v1=f'{p}')
    return p, str(p)


@frame_language.pinned
def _inside(root: Path, path: str = "") -> tuple[Path | None, str]:
    """Resolve a task-relative path.  Containment prevents cross-task races, not access:
    Praxis can open another task rooted anywhere visible to the runtime."""
    raw = str(path or ".").strip()
    p = Path(raw).expanduser()
    candidate = p if p.is_absolute() else root / p
    try:
        candidate = candidate.resolve()
        candidate.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        return None, frame_language.text('forge.io.2', v1=f'{root}', v3=f'{exc}')
    return candidate, ""


def _hash(path: Path, *, full: bool = False) -> str:
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return digest if full else digest[:16]
    except OSError:
        return ""


@frame_language.pinned
def _cap(text: str, limit: int = 16000) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    head = int(limit * .62)
    tail = int(limit * .33)
    return text[:head] + frame_language.text('forge.support.0', v1=f'{len(text) - head - tail}') + text[-tail:]


@frame_language.pinned
def _task_root(task_id: str) -> tuple[dict | None, Path | None, str]:
    task = get(task_id)
    if not task:
        # A run/turn id (ResultRef run=, receipts) is a frequent mistaken task_id. Name the
        # difference and the home route; never silently fall back to the home scope.
        if re.fullmatch(r"run-[0-9A-Za-z_.:-]+", str(task_id or "")):
            return None, None, frame_language.text('forge.io.run_id_not_task',
                                                   task_id=f'{task_id}')
        return None, None, frame_language.text('forge.io.3', v1=f'{task_id}')
    try:
        raw_root = str(task["root"])
        root = Path(raw_root) if task.get("scope") in {"host", "windows"} else Path(raw_root).resolve()
    except (KeyError, OSError):
        return task, None, frame_language.text('forge.io.4')
    if task.get("scope") in {"host", "windows"}:
        return task, root, ""
    if not root.is_dir():
        return task, None, _missing_root_reason(task, root)
    return task, root, ""


def _control_root(task_id: str, action: str) -> tuple[dict | None, Path | None, str]:
    task, root, error = _task_root(task_id)
    if error and task and str(action or "").strip().lower() in {'stop','poll','list','payload','events'}:
        return task, Path(str(task.get("root") or ".")), ""
    return task, root, error


@frame_language.pinned
def _missing_root_reason(task: dict, root: Path) -> str:
    """Почему корня нет — и «не существовал» здесь не то же самое, что «пропал».

    ⚠ 28.07. Раньше обе беды говорили одно: «корень задачи пропал». Для задач
    code-c280f6e7 и code-f758ea57 это была неправда в самом важном месте: сам worktree
    лежал на диске целым, а подкаталога в нём не было НИ РАЗУ (см. `_worktree_would_miss`).
    Праксис прочитала «пропал», сделала единственный вывод, который из этого слова следует
    («восстанавливать потерянный worktree цель прямо запрещала»), и закрыла задачу по
    ложной причине. Слово, которое сообщает о причине, обязано её знать."""
    close_hint = ("" if task.get("status") in {"done", "abandoned"}
                  else frame_language.text('forge.overview.4'))
    wt_raw = str(task.get("worktree_root") or "")
    if wt_raw:
        try:
            wt = Path(wt_raw).resolve()
            inside = root == wt or wt in root.parents
        except OSError:
            wt, inside = None, False
        if inside and wt is not None and wt.is_dir():
            try:
                rel = root.relative_to(wt).as_posix()
            except ValueError:
                rel = str(root)
            return (frame_language.text('forge.overview.5', v1=f'{root}', v3=f'{wt}', v5=f'{rel}', v7=f'{close_hint}'))
        if inside and wt is not None:
            return frame_language.text('forge.overview.6', v1=f'{root}', v3=f'{wt}', v5=f'{close_hint}')
    return frame_language.text('forge.overview.3', v1=f'{root}', v3=f'{close_hint}')


def _manifest_hints(root: Path) -> list[str]:
    return [row["command"] for row in forge_intelligence.discovered_checks(root)]


@frame_language.pinned
def _contract_text(task: dict) -> str:
    """Расписка контракта задачи: критерии готовности и команды проверки, построчно.

    06.10: контракт сохраняется в task.json при старте (success_criteria +
    verify_commands). Ориентация и finish survey обязаны показывать ОДИН И ТОТ ЖЕ
    контракт, поэтому текст собирается здесь один раз. Контракт — advisory-расписка,
    не гейт: критики советуют, не блокируют (закон 3 AGENTS.md)."""
    criteria = [str(c).strip() for c in (task.get("success_criteria") or []) if str(c).strip()]
    verify_commands = [str(c).strip() for c in (task.get("verify_commands") or []) if str(c).strip()]
    if not criteria and not verify_commands:
        return ""
    rows = [frame_language.text('forge.support.1')]
    for index, criterion in enumerate(criteria, 1):
        rows.append(f"  {index}. {criterion}")
    for command in verify_commands:
        rows.append(f"  $ {command}")
    return "\n".join(rows)


def _task_tree_sha(root: Path) -> str:
    """A reusable green check requires a clean tree, not merely the same HEAD.

    06.10: `_git_text` при отказе git возвращает диагностическую строку «[git …]», а
    не пустоту; hex-проверка отсеивает её, чтобы диагностикой не «дедупились» разные
    деревья. Dirty index/worktree/untracked inputs invalidate the HEAD tree proof;
    a Git error also refuses reuse. Non-git roots have no comparable tree."""
    git = _git_root(root)
    if git is None:
        return ""
    status = _git_text(git, "status", "--porcelain", "--untracked-files=normal")
    if status.strip():
        return ""
    sha = _git_text(git, "rev-parse", "HEAD^{tree}").strip()
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else ""


@frame_language.pinned
def _dedup_against_green(task_id: str, tree_sha: str, checks: list[dict]) -> tuple[list[dict], list[str]]:
    """Убрать из новой матрицы команды, уже зелёные НА ЭТОМ ЖЕ дереве. -> (checks, notes).

    06.10. Повторный заход в задачу гонял одну и ту же матрицу заново — а зелёный
    прогон на неизменном дереве доказывает ровно то же, что доказал в прошлый раз.
    Ключ дедупа — байт-идентичная команда + тот же tree-sha; зелёное на другом
    дереве ничего не доказывает и не дедупится. Прошлое читается из записанных
    verifications-юнитов задачи. Замена — та же команда с skip=True и статусом
    skipped_already_green: supervisor пишет расписку, не запуская процесс.
    advisory-экономия, не блок (закон 3 AGENTS.md)."""
    if not tree_sha:
        return checks, []
    # статус result.json пишется только терминальным матрицам; request.json знает
    # лишь starting/running — так отличаем законченное прошлое от живого
    _TERMINAL_MATRIX = {"passed", "failed", "passed_with_skips", "stopped", "error"}
    green: dict[str, str] = {}      # command -> "unit_id/check-id" первой зелёной
    for row in _units(task_id, "verifications"):
        if row.get("status") not in _TERMINAL_MATRIX:
            continue
        if str(row.get("tree_sha") or "") != tree_sha:
            continue      # зелёное на другом дереве — не доказательство для этого
        unit = str(row.get("id") or "")
        for check_row in (row.get("checks") or []):
            if str(check_row.get("status") or "") != "passed":
                continue
            command = str(check_row.get("command") or "").strip()
            if command and command not in green:
                green[command] = f"{unit}/{check_row.get('id') or ''}"
    if not green:
        return checks, []
    out: list[dict] = []
    notes: list[str] = []
    for row in checks:
        ref = green.get(str(row.get("command") or "").strip())
        if not ref:
            out.append(row)
            continue
        skipped = dict(row)
        skipped["skip"] = True
        skipped["skip_status"] = "skipped_already_green"
        skipped["skip_reference"] = ref
        out.append(skipped)
        notes.append(frame_language.text("forge.execution.118", v0=f"{row.get('id') or row.get('command')}", v2=f"{ref}", v4=f"{tree_sha[:10]}"))
    return out, notes


def _contract_evidence(task: dict, verification_rows: list[dict]) -> dict:
    """Сводка контракта по матрицам задачи: met/unmet/unknown на каждую команду.

    06.10. Команда метится met, если хоть одна её проверка прошла passed или была
    дедупнута как skipped_already_green; unmet — лучший доказанный статус failed;
    unknown — прогонов не было вовсе (или они кончились error/таймаутом — это не
    вердикт). Отдаётся в finish survey и урок как advisory; finish не блокирует
    (закон 3 AGENTS.md). Пустой dict = контракта не было."""
    criteria = [str(c).strip() for c in (task.get("success_criteria") or []) if str(c).strip()]
    commands = [str(c).strip() for c in (task.get("verify_commands") or []) if str(c).strip()]
    if not criteria and not commands:
        return {}
    _RANK = {"skipped_already_green": 3, "passed": 3, "failed": 2, "timed_out": 1}
    _TERMINAL_MATRIX = {"passed", "failed", "passed_with_skips", "stopped", "error"}
    rank_by_command: dict[str, int] = {}
    for row in verification_rows:
        if row.get("status") not in _TERMINAL_MATRIX:
            continue      # живая матрица ничего ещё не доказала
        for check_row in (row.get("checks") or []):
            command = str(check_row.get("command") or "").strip()
            rank = _RANK.get(str(check_row.get("status") or ""), 0)
            if not command or not rank:
                continue
            if rank > rank_by_command.get(command, 0):
                rank_by_command[command] = rank
    met = sum(1 for c in commands if rank_by_command.get(c, 0) >= _RANK["passed"])
    unmet = sum(1 for c in commands if rank_by_command.get(c, 0) == _RANK["failed"])
    unknown = len(commands) - met - unmet
    return {"criteria": criteria,
            "verify": {"met": met, "unmet": unmet, "unknown": unknown}}


@frame_language.pinned
def _coordinator_state(task: dict) -> dict:
    task_id = str(task["id"])
    checkpoint = _read_json(_task_dir(task_id) / "coordinator-checkpoint.json", {}) or {}
    pending = [{"agent_id": r["id"], "role": r.get("role"), "status": r.get("status"),
                "result_sha256": r.get("result_sha256"),
                "disposition": r.get("current_disposition") or {}}
               for r in _worker_tree(task_id) if r.get("result_sha256")
               and (r.get("current_disposition") or {}).get("disposition") not in {"integrated", "irrelevant"}]
    return {"goal": task.get("goal"), "success_criteria": task.get("success_criteria") or [],
            "verify_commands": task.get("verify_commands") or [], "pending_results": pending,
            "unresolved_reviews": checkpoint.get("unresolved_reviews") or [],
            "checkpoint": checkpoint, "next_action": checkpoint.get("next_action") or frame_language.text('forge.lifecycle.65')}


@frame_language.pinned
def _orientation_text(task: dict) -> str:
    root = Path(task["root"])
    # Наблюдение за чужим upstream дописывается ПОСЛЕ кап-среза и у всех бэкендов:
    # это единственное место, где она читает про глаз на чужой репозиторий, не спрашивая.
    if task.get("scope") == "host":
        return serverd_client.workspace_inspect(
            str(root), "orientation", base=str(task.get("base_commit") or "")
        ) + _upstream_note(task)
    if task.get("scope") == "windows":
        return body_client.workspace_inspect(
            str(root), "orientation", base=str(task.get("base_commit") or "")
        ) + _upstream_note(task)
    git = _git_root(root)
    top: list[str] = []
    try:
        for p in sorted(root.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:80]:
            if p.name in _SKIP_DIRS:
                continue
            top.append(p.name + ("/" if p.is_dir() else ""))
    except OSError:
        pass
    counts: dict[str, int] = {}
    seen = 0
    try:
        for p in root.rglob("*"):
            if seen >= 10000:
                break
            if not p.is_file() or any(part in _SKIP_DIRS for part in p.parts):
                continue
            seen += 1
            lang = _LANG.get(p.suffix.lower())
            if lang:
                counts[lang] = counts.get(lang, 0) + 1
    except OSError:
        pass
    languages = ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])) or frame_language.text('forge.overview.7')
    instructions = []
    for name in ("AGENTS.md", "CLAUDE.md", "README.md", "CONTRIBUTING.md"):
        if (root / name).is_file():
            instructions.append(name)
    model = forge_intelligence.project_model(root)
    adapters = ", ".join(
        f"{row['language']}:{row['server'] or row['mode']}" for row in model.get("adapters", [])
    ) or frame_language.text('forge.overview.8')
    lessons = forge_learning.recall(STATE_DIR, str(task.get("goal") or ""), root, limit=3)
    lines: list[str] = []
    # Контракт — ПЕРВОЙ секцией: пока не прочитаны обзоры и кандидаты проверок, она
    # уже знает, по каким признакам задача считается сделанной (06.10).
    contract = _contract_text(task)
    if contract:
        lines.append(contract)
    lines.extend([
        frame_language.text('forge.overview.9', v1=f"{task['id']}", v3=f"{task['goal']}"),
        frame_language.text('forge.overview.10', v1=f'{root}'),
        frame_language.text('forge.overview.16', v1=f"{task.get('isolation')}") + (f"; proposal {task.get('proposal_id')}" if task.get("proposal_id") else ""),
        *([frame_language.text('forge.overview.20', v1=f"{task['isolation_note']}")]
          if str(task.get("isolation_note") or "").strip() else []),
        frame_language.text('forge.overview.11', v1=f'{languages}'),
        frame_language.text('forge.overview.12', v1=f"{', '.join(top) or frame_language.text('forge.overview.21')}"),
        frame_language.text('forge.overview.13', v1=f"{', '.join(instructions) or frame_language.text('forge.overview.22')}"),
        frame_language.text('forge.support.2', v1=f'{adapters}'),
    ])
    if task.get('proposal_id'):
        lines.insert((1 if contract else 0) + 3, frame_language.text(
            'forge.proposal.orientation', proposal=task['proposal_id'], root=root, task=task['id']))
    else:
        lines.append(frame_language.text('forge.overview.14', v1=', '.join(_manifest_hints(root))
                                         or frame_language.text('forge.overview.23')))
    if lessons:
        lines.append(frame_language.text('forge.overview.17') + forge_learning.format_recall(lessons))
    if git:
        lines += [
            frame_language.text('forge.support.3', v1=f'{git}'),
            frame_language.text('forge.support.4') + (_git_text(git, "status", "--short", "--branch") or frame_language.text('forge.overview.19')),
            frame_language.text('forge.overview.18') + _git_text(git, "log", "-5", "--oneline", "--decorate"),
        ]
    else:
        lines.append(frame_language.text('forge.overview.15'))
    return (_cap("\n".join(lines), 12000) + _upstream_note(task)
            + "\nCOORDINATOR STATE\n" + json.dumps(_coordinator_state(task), ensure_ascii=False))


# ─── Пробуждение-на-готово ────────────────────────────────────────────────────
# Forge сам никого не будит. Эти чистые функции дают её wake-машине увидеть, что
# ВОРКЕР завершился (готово/упал), РОВНО ОДИН раз (идемпотентно через wake_seen.json),
# с приоритетом задачи: urgent → немедленное окно, normal → ближайшее часовое.
# Кадр — приглашение к её плоду, не задача-повинность.
_WAKE_SEEN = STATE_DIR / "wake_seen.json"
_WAKE_TERMINAL = {"done", "failed", "error"}
_WAKE_RECENT_SEC = int(os.getenv("PRAXIS_FORGE_WAKE_RECENT_SEC", str(6 * 3600)))


def _norm_priority(value: str) -> str:
    v = str(value or "").strip().lower()
    return "urgent" if v in {"urgent", "high", "срочно", "важно"} else "normal"


def _wake_load_seen() -> set:
    try:
        return set(json.loads(_WAKE_SEEN.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _wake_save_seen(seen: set) -> None:
    try:
        _atomic_json(_WAKE_SEEN, sorted(seen))
    except Exception:
        pass


def _wake_parse_iso(s: str) -> float:
    try:
        return _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _dedicated_adapter(value: dict | None) -> bool:
    return isinstance(value, dict) and bool(value.get("self_review") or value.get("source_update"))


def _scan_worker_completions() -> list[dict]:
    """Терминальные результаты ВОРКЕРОВ (не scout/reviewer) за недавнее окно."""
    out: list[dict] = []
    now = time.time()
    for aj in TASKS_DIR.glob("*/agents/*/result.json"):
        try:
            # errors="replace": один битый байт в тексте результата НЕ должен делать
            # завершённого воркера невидимым — иначе это та же тихая слепота.
            d = json.loads(aj.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if str(d.get("role") or "worker") != "worker":
            continue
        status = str(d.get("status") or "").strip().lower()
        if status not in _WAKE_TERMINAL:
            continue
        fin = _wake_parse_iso(d.get("finished") or "")
        if fin and _WAKE_RECENT_SEC > 0 and now - fin > _WAKE_RECENT_SEC:
            continue
        task_id = aj.parent.parent.parent.name
        agent_id = aj.parent.name
        try:
            task = json.loads((TASKS_DIR / task_id / "task.json").read_text(
                encoding="utf-8", errors="replace"))
        except Exception:
            task = {}
        request = _read_json(aj.parent / "request.json", {}) or {}
        if _dedicated_adapter(task) or _dedicated_adapter(request) or task.get("linked_work"):
            continue
        priority = _norm_priority(task.get("priority"))
        verdict_escalation = ""
        if verdict_close_enabled() and priority == "normal":
            # 07.10 (oro/forge-verdict-0710): дефинитивный вердикт контракта —
            # повод закрыть forge-цикл сейчас, а не ждать часового окна. Вердикт
            # «неизвестен» остаётся на обычном пути (grace-окно живо). Вердикт
            # считается из уже прочитанного task — без второго обхода каталога.
            verdict = _verdict_for(task)
            if verdict in ("выполнен", "не выполнен"):
                priority = "urgent"
                verdict_escalation = verdict
        out.append({
            "key": f"{task_id}:{agent_id}",
            "task_id": task_id, "agent_id": agent_id,
            "priority": priority,
            "status": status,
            "goal": str(task.get("goal") or "")[:140],
            "summary": str(d.get("result") or "").strip().replace("\n", " ")[:300],
            **({"verdict_escalation": verdict_escalation} if verdict_escalation else {}),
        })
    return out


def verdict_close_enabled() -> bool:
    """PRAXIS_FORGE_CLOSE_ON_VERDICT=on — её рычаг, по умолчанию off (закон 2).

    07.10 (oro/forge-verdict-0710): читается при каждом скане, не на импорте —
    переворот рычага не требует рестарта раннера, откат тоже. Форма как у
    PRAXIS_WORK_ENGINE: {"1","true","yes","on"} после lower().
    """
    return str(os.getenv("PRAXIS_FORGE_CLOSE_ON_VERDICT", "off") or "").strip().lower() in {
        "1", "true", "yes", "on"}


def _verdict_for(task: dict) -> str:
    """Вердикт контракта задачи одним словом — из единого источника forge_learning.

    07.10: та же сводка met/unmet/unknown, что у finish и урока
    (_contract_evidence по терминальным матрицам). Никаких новых суждений: нет
    контракта или не решён — «неизвестно», путь нормальный.
    """
    try:
        evidence = _contract_evidence(task, _units(str(task.get("id") or ""), "verifications"))
        if not evidence:
            return "неизвестно"
        import forge_learning
        return forge_learning.contract_status(evidence)
    except Exception:
        return "неизвестно"


def _ordinary_completions(seen):
    # The linked store owns returns even if its pump is switched off or a card is torn.
    folder = BASE / "memory" / "work" / "linked"
    try:
        linked = {p.name for p in folder.iterdir()}
    except FileNotFoundError:
        linked = set()
    return [c for c in _scan_worker_completions()
            if c["key"] not in seen and c["key"].partition(":")[0] not in linked
            and c.get("task_id") not in linked]


def has_urgent_pending() -> bool:
    """Peek (без пометки): есть ли непоказанный терминальный воркер urgent-задачи."""
    return any(c["priority"] == "urgent" for c in _ordinary_completions(_wake_load_seen()))


def pending_completions(consume: bool = True) -> list[dict]:
    """Legacy wake and hourly frame share custody routing with the event pump."""
    import tasks as self_tasks
    seen = _wake_load_seen()
    waiting = {f"{task}:{unit}" for task, unit in self_tasks.selected_forge_pairs()}
    fresh = [c for c in _ordinary_completions(seen) if c["key"] not in waiting]
    if consume and fresh:
        for c in fresh:
            seen.add(c["key"])
        _wake_save_seen(seen)
    return fresh


def mark_seen(keys) -> None:
    """Пометить показанными конкретные ключи (urgent-путь потребляет только их)."""
    keys = [str(k) for k in (keys or []) if k]
    if not keys:
        return
    seen = _wake_load_seen()
    seen.update(keys)
    _wake_save_seen(seen)


@frame_language.pinned
def wake_invitation(items: list[dict]) -> str:
    """Кадр-приглашение: её плод пришёл, не повинность."""
    if not items:
        return ""
    lines = []
    for c in items:
        mark = "⚡" if c["priority"] == "urgent" else "•"
        # ⚠ 10.08.2026: у исхода стало три вида, а не два. «Исчерпал ходы» — это не
        # падение (работа сделана частично и лежит в diff) и не завершение.
        if c["status"] == "done":
            verb = frame_language.text('forge.wake.done')
        elif c["status"] == "stalled":
            verb = frame_language.text('forge.wake.stalled')
        else:
            verb = frame_language.text('forge.wake.failed', status=f"{c['status']}")
        goal = c["goal"] or c["task_id"]
        verdict = str(c.get("verdict_escalation") or "").strip()
        # The stored verdict stays canonical; only its displayed caption is localized.
        verdict_note = (" " + frame_language.text(
            'forge.wake.contract', verdict=forge_learning.format_contract_status(verdict))
            if verdict else "")
        lines.append(frame_language.text(
            'forge.wake.line', mark=mark, goal=f"{goal}", task_id=f"{c['task_id']}",
            verb=verb, contract=verdict_note, summary=f"{c['summary']}"))
    return frame_language.text('forge.wake.header') + "\n" + "\n".join(lines)


# ─── PASS 30 Этап 1: события вместо поллинга ─────────────────────────────────
# Завершение/падение юнита рождает durable-событие core.events (пишет и сам
# воркер из своего процесса, и родитель на spawn-fail/stop). Реконсайлер ниже —
# страховка на классы, где писать некому: супервизор убит (result.json не
# появится никогда), воркер завис (wall-clock срока у него нет), эмит упал.
# Идемпотентность — dedup_key юнита в журнале; wake_seen старого пути читается
# как «уже показано» (миграция: исторические завершения не будят заново).
_RECON_STATE = {"ts": 0.0}
_RECON_MIN_SEC = 60.0
_SPAWN_GRACE_SEC = 120.0   # status=starting без pid — не трактовать как падение (шов спавна)


def emit_unit_event(task_id: str, unit_id: str, result: dict | None,
                    request: dict | None = None) -> None:
    """Terminal-событие юнита в core.events. Best-effort: никогда не бросает."""
    try:
        task = _read_json(_task_dir(task_id) / "task.json", {}) or {}
        unit_dir = _unit_dir(task_id, "agents", unit_id)
        request = request or _read_json(unit_dir / "request.json", {}) or {}
        if _dedicated_adapter(task) or _dedicated_adapter(request):
            return  # Dedicated coordinator owns delivery; never an ordinary agent turn.
        from core import events as core_events
        from core import subagents as core_subagents
        # Only stamp bytes belonging to the caller's result. A reused unit
        # directory can already hold a newer generation when we reach here.
        digest = ""
        if task.get("linked_work") and isinstance(result, dict) and (
                result.get("generation") or result.get("status") in {"stopped", "error"}):
            # A failed launch has no worker generation. Only a release bound
            # to this exact request/result pair can stand in for one.
            if (result.get("status") == "error" and not result.get("generation")
                    and not _failed_agent_start(unit_dir, request or {})):
                return
            raw = (unit_dir / "result.json").read_bytes()
            if json.loads(raw) != result:
                return
            digest = hashlib.sha256(raw).hexdigest()
        payload = core_subagents.normalize(
            task_id, unit_id, result, request=request, task=task, unit_dir=str(unit_dir),
            result_sha256=digest)
        core_events.emit("subagent_result", "forge", payload=payload,
                         dedup_key=core_subagents.event_key(task_id, unit_id))
    except Exception:
        log.debug("emit_unit_event(%s/%s) не записался", task_id, unit_id, exc_info=True)
        return
    # 25.09 (G §1): исход узла — ещё и уведомление в накопитель: она узнаёт о нём в
    # ближайшем вводе модели, не дожидаясь Пробуждения. Best-effort, как и событие.
    try:
        from core import notices as core_notices
        # This is the actual retained result, not a model-supplied path or recap.
        result_path = unit_dir / "result.json"
        result_ref = {}
        if result_path.is_file():
            raw_result = result_path.read_bytes()
            result_ref = {"path": str(result_path),
                          "sha256": hashlib.sha256(raw_result).hexdigest(),
                          "bytes": len(raw_result)}
        core_notices.note_node(
            task_id=str(task_id), unit_id=str(unit_id), status=str(payload.get("status") or ""),
            goal=str(payload.get("goal") or ""), origin_chat=str(payload.get("origin_chat") or ""),
            run_id=str(payload.get("run_id") or ""), work_ref=payload["work_ref"],
            audience=str(payload.get("audience") or "owner"), result_ref=result_ref)
    except Exception:
        log.debug("уведомление об узле %s/%s не легло", task_id, unit_id, exc_info=True)


def _backfill_sec() -> float:
    """Окно бэкфилла реконсайлера (часы, живое чтение). За окном — не фабрикуем,
    а честно импортируем в wake_seen С ЗАПИСЬЮ О ПРОПУСКЕ (лог): деплой-день не
    будит археологией, а работающая система сканирует каждую минуту — внутри окна
    ничего не стареет незамеченным (обрыв 6ч старого пути был БЕЗ записи)."""
    try:
        return max(1.0, float(os.getenv("PRAXIS_FORGE_EVENT_BACKFILL_H", "24") or 24)) * 3600.0
    except ValueError:
        return 24 * 3600.0


@frame_language.pinned
def _unpublished_agent(directory: Path, request: dict) -> bool:
    return (request.get("status") == "starting" and request.get("supervisor_publication_required")
            and not request.get("supervisor_pid") and not request.get("process_identity")
            and not request.get("wait_launch_id")
            # A bound Windows Job is already a launch even if the coordinator
            # died before publishing the PID in request.json. Keep its custody
            # record intact for reconciliation; never replace it on retry.
            and not any((directory / name).exists() for name in
                        ("checkpoint.json", "events.jsonl", "result.json", "windows-job.json")))


def reconcile_subagent_events(force: bool = False) -> int:
    """Сфабриковать события, которые некому было записать. -> сколько записано.

    (а) терминальный result.json без события (старый воркер/упавший эмит/даунтайм);
    (б) супервизор мёртв, result.json нет → failed-сирота;
    (в) воркер жив дольше PRAXIS_FORGE_AGENT_OVERDUE_MIN → timeout-СИГНАЛ один раз
    (воркер НЕ убивается; рычаги poll/stop — её).
    Всё — в пределах _backfill_sec(): древнее импортируется в wake_seen с логом
    (запись о пропуске, не тишина); это же ограничивает ложный overdue при
    pid-reuse свежими юнитами."""
    now = time.time()
    if not force and now - _RECON_STATE["ts"] < _RECON_MIN_SEC:
        return 0
    _RECON_STATE["ts"] = now
    emitted = 0
    archived: list[str] = []
    try:
        from core import events as core_events
        from core import subagents as core_subagents
    except Exception:
        return 0
    try:
        known = core_events.known_keys()
        versions = None
        shown_by_old_path = _wake_load_seen()
        overdue_sec = core_subagents.overdue_minutes() * 60.0
        backfill = _backfill_sec()
        for req_path in TASKS_DIR.glob("*/agents/*/request.json"):
            try:  # один битый юнит не смеет ослепить проход по остальным
                unit_dir = req_path.parent
                task_id = unit_dir.parent.parent.name
                unit_id = unit_dir.name
                task = get(task_id) or {}
                if _dedicated_adapter(task):
                    continue
                linked = bool(task.get("linked_work"))
                request = _read_json(req_path, {}) or {}
                queued = isinstance(request, dict) and request.get("status") == "queued"
                if not isinstance(request, dict) or not request or _dedicated_adapter(request) or (queued and not linked):
                    continue
                base_key = core_subagents.event_key(task_id, unit_id)
                shown = base_key in known or f"{task_id}:{unit_id}" in shown_by_old_path
                created = _wake_parse_iso(request.get("created") or "")
                age = (now - created) if created else float("inf")
                if shown and not linked and (not overdue_sec or age <= overdue_sec or age > backfill):
                    continue
                # No role filter here. A stalled reviewer also needs a signal.
                result = _read_json(unit_dir / "result.json")
                if queued and not (isinstance(result, dict) and result.get("never_started") is True):
                    continue
                if not isinstance(result, dict) and (
                        _unpublished_agent(unit_dir, request) or _bound_child_wait(unit_dir, request)):
                    continue
                if isinstance(result, dict) and result.get('status') in _LIVE_UNIT_STATES:
                    continue
                if isinstance(result, dict):
                    if linked:
                        # A previous loss, generation or legacy acknowledgement cannot
                        # speak for a new immutable result. Avoid re-emitting after compaction.
                        import work_receipts
                        fact = work_receipts.recover(BASE, task_id, unit_id)
                        if not work_receipts.Outcome.read(fact).can_finish_wait or fact["kind"] != "worker":
                            continue
                        if versions is None:
                            versions = core_events.linked_versions()
                        candidate = core_subagents.normalize(
                            task_id, unit_id, result, request=request, task=task,
                            result_sha256=fact["result_sha"])
                        if (base_key, core_events.worker_version(candidate)) not in versions:
                            emit_unit_event(task_id, unit_id, result, request=request)
                            emitted += 1
                        continue
                    if shown:
                        continue
                    fin = _wake_parse_iso(result.get("finished") or "") or created
                    if not fin or now - fin > backfill:
                        archived.append(f"{task_id}:{unit_id}")
                        continue
                    emit_unit_event(task_id, unit_id, result, request=request)
                    emitted += 1
                    continue
                age = (now - created) if created else float("inf")
                if age < _SPAWN_GRACE_SEC:
                    continue
                # A legacy "seen" entry may be only an archival skip. An exact
                # authored wait survives it. Keep ordinary backfill unchanged.
                expected = False
                if linked:
                    import work_lifecycle
                    expected = work_lifecycle.expects_worker(BASE, task_id, unit_id)
                    if expected:
                        shown = any(e.get("dedup_key") == base_key
                                    and e.get("source") == "forge"
                                    and e["payload"].get("forge_status") == "lost"
                                    and e["payload"].get("status") == "failed"
                                    and e["payload"].get("role") == request.get("role")
                                    and e["payload"].get("task_id") == task_id
                                    and e["payload"].get("agent_id") == unit_id
                                    and e["payload"].get("started_at") == request.get("created")
                                    for e in core_events.forge_publications(set()))
                if age > backfill and not expected:
                    if not shown:
                        archived.append(f"{task_id}:{unit_id}")
                    continue
                pid = int(request.get("supervisor_pid") or 0)
                if not _pid_alive(pid, request.get("supervisor_started_at") or ""):
                    # wake_seen-гард: после доставки мост пометил юнит — компакт
                    # журнала не воскрешает мёртвого (журнал забыл, мост помнит).
                    if base_key in known or f"{task_id}:{unit_id}" in shown_by_old_path:
                        continue
                    # The selected unit may have acquired a new physical PID
                    # while this pass held the old request. A false lost would
                    # occupy the same delivery key as its eventual real result.
                    with _mutation_lock(task_id, timeout=.1):
                        latest = _read_json(req_path, {}) or {}
                        if (latest != request or (unit_dir / "result.json").exists()
                                or _bound_child_wait(unit_dir, latest)
                                or _pid_alive(pid, request.get("supervisor_started_at") or "")):
                            continue
                        emit_unit_event(task_id, unit_id,
                                        {"status": "lost", "finished": _now(),
                                         "error": frame_language.text('forge.reconcile.supervisor_lost')},
                                        request=request)
                        emitted += 1
                elif overdue_sec and backfill >= age > overdue_sec:
                    overdue_key = core_subagents.event_key(task_id, unit_id, "overdue")
                    # второй страж — wake_seen (мост насоса): компакт журнала забывает
                    # ключ, но повторно сигналить о том же живом воркере не надо
                    if (overdue_key in known
                            or f"{task_id}:{unit_id}:overdue" in shown_by_old_path):
                        continue
                    task = _read_json(_task_dir(task_id) / "task.json", {}) or {}
                    payload = core_subagents.normalize(
                        task_id, unit_id,
                        {"status": "timed_out", "finished": _now(),
                         "error": frame_language.text(
                             'forge.reconcile.overdue',
                             minutes=f"{core_subagents.overdue_minutes()}")},
                        request=request, task=task,
                        unit_dir=str(unit_dir))
                    core_events.emit("subagent_result", "forge", payload=payload,
                                     dedup_key=overdue_key)
                    emitted += 1
            except Exception:
                log.debug("reconcile: юнит %s пропущен (битые данные)", req_path,
                          exc_info=True)
        if archived:
            mark_seen(archived)
            log.info("forge-реконсайлер: %d юнитов старше окна бэкфилла — "
                     "импортированы как показанные (запись о пропуске, не тишина): %s",
                     len(archived), ", ".join(archived[:8]))
    except Exception:
        log.debug("reconcile_subagent_events упал", exc_info=True)
    # Тот же тик, но СВОЙ счёт: брошенные задачи — отдельный класс пропажи, и число
    # событий по юнитам не должно от него зависеть.
    try:
        reconcile_lost_tasks()
    except Exception:
        log.debug("reconcile_lost_tasks упал", exc_info=True)
    # Четвёртый класс, и снова свой счёт: СДАННАЯ задача не знает судьбы своего
    # предложения. Жнец брошенных сюда не доходит — он обходит только `active`.
    try:
        reconcile_submitted_tasks()
    except Exception:
        log.debug("reconcile_submitted_tasks упал", exc_info=True)
    # И третий класс на том же тике: чужой репозиторий — не юнит и не задача, у него
    # свой редкий такт (см. check_upstreams). Отдельный try по той же причине: слепота
    # к чужому HEAD не имеет права ослепить контур собственных субагентов.
    try:
        check_upstreams()
    except Exception:
        log.debug("check_upstreams упал", exc_info=True)
    return emitted


# Сколько тишины делает задачу «потерянной из виду». Не уборка и не срок жизни:
# по истечении она НЕ закрывается и ничего не отменяется — она БУДИТ.
TASK_ABANDONED_SEC = _env_sec("PRAXIS_FORGE_TASK_ABANDONED_H", 6.0, scale=3600.0)


@frame_language.pinned
def _last_trace_line(task_id: str, limit: int = 3) -> str:
    """Что по задаче наблюдаемо СДЕЛАНО — прежде чем звать её продолжать.

    ⚠ 01.08: `hcode-d8799ba2` («проверить свежие fail2ban-баны и разбанить по прямой
    просьбе владельца») получила ярлык «потеряна из виду» через шесть часов — а в её журнале
    три успешные хост-команды, последняя `Unbanning 203.0.113.59 …`. Работа была
    сделана. Текст пробуждения говорил только о тишине, поэтому, вернувшись, она узнала
    бы про порог молчания и ничего — про уже сделанное. Это ровно шов «артефакт ≠
    доставка ≠ статус»: работу либо переделывают, либо бросают как несделанную.

    Служебные отметки самой петли (старт, потеря, возврат) отсеиваются: они говорят о
    жизни ярлыка, а не о работе.
    """
    rows = _events(task_id, limit=40)
    keep = [row for row in rows if str(row.get("kind") or "")
            not in ("task_lost", "task_started", "task_reopened")]
    if not keep:
        return ""
    bits = []
    for row in keep[-max(1, int(limit)):]:
        kind = str(row.get("kind") or "?")
        text = " ".join(str(row.get("summary") or row.get("result") or "").split())
        bits.append(f"{kind}: {text[:110]}" if text else kind)
    return frame_language.text('forge.support.5') + "; ".join(bits) + "."


@frame_language.pinned
def _root_state_line(task: dict) -> str:
    """Цел ли корень задачи. «Продолжить тем же id» стоит разной цены, когда рабочее
    дерево на месте и когда его снесли, — и знать это надо ДО того, как продолжать."""
    root_raw = str(task.get("root") or "").strip()
    if not root_raw:
        return frame_language.text('forge.overview.25')
    try:
        alive = Path(root_raw).is_dir()
    except OSError:
        alive = False
    if alive:
        return frame_language.text('forge.overview.26', v1=f'{root_raw}')
    return (frame_language.text('forge.overview.24', v1=f'{root_raw}'))


#: Задача жива, пока не вынесен исход. `submitted` тоже жива: её предложение ещё ждёт
#: решения Praxis, и рабочее дерево под ним трогать нельзя.
LIVE_TASK_STATUSES = frozenset({"active", "submitted", "lost"})


def active_proposal_ids() -> frozenset[str]:
    """Предложения, за которыми стоит незакрытая coding-задача.

    Нужен уборщику оболочек `selfdev.reconcile`: рабочее дерево живой задачи и брошенная
    оболочка выглядят для него одинаково, а цена ошибки — потерянный код (13.08.2026,
    `code-eeb2f170`). Чтение, без побочных эффектов; форж — источник правды о том, кто
    сейчас в дереве.
    """
    if not TASKS_DIR.is_dir():
        return frozenset()
    live: set[str] = set()
    for path in TASKS_DIR.glob("*/task.json"):
        try:
            task = _read_json(path)
        except Exception:
            continue
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "") not in LIVE_TASK_STATUSES:
            continue
        proposal_id = str(task.get("proposal_id") or "").strip()
        if proposal_id:
            live.add(proposal_id)
    return frozenset(live)


@frame_language.pinned
def live_tasks_brief() -> list[str]:
    """Незакрытые coding-задачи одной строкой каждая: id, статус, агенты, цель.

    Читается из того же `task.json`, что и всё остальное про задачу; вычислений нет,
    поэтому вызывать можно из любого прибора, который отвечает на «что сейчас во мне».
    """
    if not TASKS_DIR.is_dir():
        return []
    rows: list[tuple[str, str]] = []
    for path in TASKS_DIR.glob("*/task.json"):
        try:
            task = _read_json(path)
        except Exception:
            continue
        if not isinstance(task, dict):
            continue
        status = str(task.get("status") or "")
        if status not in LIVE_TASK_STATUSES:
            continue
        task_id = str(task.get("id") or path.parent.name)
        agents = len(list((path.parent / "agents").glob("*"))) if (
            path.parent / "agents").is_dir() else 0
        done = len(list((path.parent / "agents").glob("*/result.json"))) if (
            path.parent / "agents").is_dir() else 0
        goal = str(task.get("goal") or "").strip().replace("\n", " ")[:70]
        rows.append((str(task.get("created") or ""),
                     frame_language.text('runs.coding.row',id=task_id,status=status,done=done,agents=agents,goal=goal)))
    return [line for _, line in sorted(rows)]


def _owns_proposal(task, *, live_only=True):
    pid = task.get('proposal_id')
    return ((not live_only or task.get('status') in LIVE_TASK_STATUSES) and task.get('cleanup') == 'selfdev'
            and isinstance(pid, str) and bool(pid) and task.get('branch') == 'proposal/' + pid
            and task.get('root') == task.get('worktree_root') == str(selfdev.worktree_path(pid).resolve()))


@frame_language.pinned
def reconcile_submitted_tasks() -> int:
    """Сданная задача узнаёт судьбу своего предложения. -> сколько закрыто.

    ⚠ 01.08. `code-32d32e70` восемь суток числилась `submitted`, а её предложение
    `de64316c` владелец смёржил через двадцать минут после сдачи. Никто этого не заметил:
    жнец брошенных обходит только `active`, а `state_line()` считает `submitted`
    активной работой — то есть её блок состояния восемь суток сообщал ей о кодинг-задаче,
    которой давно нет, и на её же вопрос «что у меня в работе» отвечал неправдой.

    Это тот же класс, что её «подготовлено вспоминается как доставлено», только с другой
    стороны: сделанное и ПРИНЯТОЕ помнится как висящее. Лечение то же самое — статус
    выводится из наблюдаемого реестра, а не из момента передачи из рук в руки.

    Пробуждения здесь НЕТ намеренно. Жнец брошенных будит, потому что её намерение могло
    пропасть молча; тут пропасть нечему — про мёрж и про отказ `selfdev` уже написал ей в
    дневник в тот же момент. Догоняющая бухгалтерия не повод отнимать у неё ход.

    Пока решения по предложению нет — не трогаем ничего: `submitted` тогда правда.
    """
    if not TASKS_DIR.is_dir():
        return 0
    settled = 0
    for path in TASKS_DIR.glob("*/task.json"):
        try:
            task = _read_json(path)
            if not isinstance(task, dict):
                continue
            if task.get('status') == 'done' and task.get('proposal_fate'):
                continue  # Any still-open exact call is reconciled on demand.
            if not (task.get('status') == 'submitted' or task.get('finish_pending')):
                # Direct proposal submit can settle the owning Forge task even
                # after a later blocked finish put the task back into active.
                if not _owns_proposal(task) or (selfdev.get(task['proposal_id']) or {}).get('status') not in ('merged', 'rejected'):
                    continue
            task_id = path.parent.name
            with _finish_lock(task_id) as (_, run):
                task = get(task_id)
                if not task or task.get('id') != task_id:
                    continue
                if task.get('finish_pending'):
                    before = task.get('status')
                    _recover_finish(task, run)
                    if task.get('status') == 'done':
                        settled += int(before != 'done')
                        continue
                    # The exact finish call may remain unresolved even when a
                    # distinct, independently recorded proposal decision closes
                    # this owning task. Neither receipt substitutes for the other.
                    if task.get('finish_pending') and not _owns_proposal(task):
                        continue
                if task.get('status') != 'submitted' and not _owns_proposal(task):
                    continue
                proposal_id = str(task.get("proposal_id") or "").strip()
                if not proposal_id:
                    continue
                proposal = selfdev.get(proposal_id)
                if not isinstance(proposal, dict):
                    # Реестр не знает предложения. Хоронить задачу по ОТСУТСТВИЮ записи
                    # нельзя — это доказательство слабее, чем вердикт. Оставляем статус и
                    # один раз записываем саму слепоту, чтобы она была видима, а не тиха.
                    if not task.get("submission_unknown_since"):
                        task["submission_unknown_since"] = _now()
                        _save_task(task)
                        _event(task_id, "task_submission_unknown", proposal=proposal_id,
                               summary=frame_language.text('forge.reconcile.proposal_unknown',
                                                           proposal=proposal_id))
                    continue
                verdict = str(proposal.get("status") or "")
                if proposal.get('id') != proposal_id or verdict not in ("merged", "rejected"):
                    continue
                # Direct publication and recovery can straddle a fresh queue
                # admission. The proposal's fate cannot end those units.
                if _unfinished_units(task_id) or _pending_swarm_work(task_id):
                    continue
                if task.get('status') != 'submitted' and (_shared_writer_reason(task_id, '')
                        or proposal.get('branch') != task.get('branch')):
                    continue
                decided_by = str(proposal.get("decided_by") or "").strip()
                who = f" ({decided_by})" if decided_by else ""
                if verdict == "merged":
                    result = frame_language.text('forge.reconcile.merged',
                                                 proposal=proposal_id, who=who)
                else:
                    reason = str(proposal.get("reason") or "").strip()
                    result = frame_language.text(
                        'forge.reconcile.rejected', proposal=proposal_id, who=who,
                        reason=(f": {reason[:200]}" if reason else ""))
                task["status"] = "done"
                task["finished"] = _now()
                task["submission_status"] = verdict
                task["submission_result"] = result
                task['proposal_fate'] = dict(proposal_id=proposal_id, status=verdict,
                                             merge_sha=proposal.get('merge_commit'), decided_by=decided_by)
                _save_task(task)
                _event(task_id, "task_submission_settled", proposal=proposal_id,
                       proposal_status=verdict, summary=result)
                settled += 1
                log.info("forge: сданная задача %s закрыта по вердикту предложения %s (%s)",
                         task_id, proposal_id, verdict)
        except Exception:
            log.debug("сверка сдачи: задача %s пропущена", path, exc_info=True)
    return settled


def _unit_last_trace(unit: Path) -> float:
    last = 0.0
    for name in ('request.json', 'events.jsonl', 'checkpoint.json', 'progress.json',
                 'result.json', 'state.json', 'handoff.json', 'stop.json', 'stop-request.json'):
        try:
            last = max(last, (unit / name).stat().st_mtime)
        except OSError:
            pass
    return last


def _task_last_trace(task_id: str, task: dict) -> float:
    """Время последней рабочей записи. Само наблюдение liveness.json меняет mtime каталога.
    Удалённых операций отсюда не видно — это честно сказано в тексте пробуждения."""
    stamps = [_wake_parse_iso(str(task.get("created") or "")),
              _wake_parse_iso(str(task.get("updated") or ""))]
    root = _task_dir(task_id)
    for name in ("events.jsonl", "task.json"):
        try:
            stamps.append((root / name).stat().st_mtime)
        except OSError:
            pass
    for kind in ("agents", "processes", "verifications"):
        base = root / kind
        if not base.is_dir():
            continue
        try:
            for unit in base.iterdir():
                stamps.append(_unit_last_trace(unit))
        except OSError:
            pass
    return max(stamps or [0.0])


@frame_language.pinned
def reconcile_lost_tasks() -> int:
    """active-задача без единого местного следа жизни дольше порога → lost + ПРОБУЖДЕНИЕ.

    ⚠ 26.07 18:56:19 она открыла hcode-c584ba6e по ПРЯМОЙ просьбе владельца (свежая ссылка
    на свадебный сайт) и бросила через 34 секунды: пять строк событий, ноль агентов, ни
    преемника, ни следа в её ходах. Нашлась она только назавтра, пятой в ряду таких же —
    19.07, 21.07, 22.07, 24.07. Потерять её намерение молча хуже, чем выполнить поздно.
    Поэтому здесь НЕ уборка: ничего не удаляется, не закрывается и не отменяется —
    задача получает честный ярлык, будит её один раз (контур subagent_result) и
    возвращается в active первым же её действием (_revive_if_lost). -> сколько разбужено.
    """
    if not TASKS_DIR.is_dir():
        return 0
    if TASK_ABANDONED_SEC <= 0:
        # Явный выключатель (PRAXIS_FORGE_TASK_ABANDONED_H=0), как у
        # PRAXIS_FORGE_AGENT_OVERDUE_MIN. Молча — нельзя: это выключенное пробуждение.
        log.info("forge-жнец брошенных задач ВЫКЛЮЧЕН (PRAXIS_FORGE_TASK_ABANDONED_H=0)")
        return 0
    try:
        from core import events as core_events
        from core import subagents as core_subagents
    except Exception:
        return 0
    now = time.time()
    woken = 0
    for path in TASKS_DIR.glob("*/task.json"):
        try:
            task = _read_json(path)
            if (not isinstance(task, dict) or str(task.get("status") or "") != "active"
                    or _dedicated_adapter(task)):
                continue
            task_id = str(task.get("id") or path.parent.name)
            if task.get('finish_pending'):
                continue
            if now - _task_last_trace(task_id, task) < TASK_ABANDONED_SEC:
                continue
            with _mutation_lock(task_id, timeout=.1, create_task_dir=False):
                task = get(task_id)
                if not task or task.get('status') != 'active' or task.get('finish_pending'):
                    continue
                if not _wake_parse_iso(str(task.get("created") or "")):
                    continue        # возраста не знаем — молчим, а не выдумываем смерть
                # Only scan review links for otherwise abandoned coordinators.
                # Their independent critics run under another task id.
                import forge_activity
                quiet_for = now - max(_task_last_trace(task_id, task),
                                      forge_activity.review_trace(task_id, now))
                if quiet_for < TASK_ABANDONED_SEC:
                    continue
                live = [row for kind in ("agents", "processes", "verifications")
                        for row in _units(task_id, kind)
                        if row.get("status") in _LIVE_UNIT_STATES]
                if live:
                    continue
                scope = str(task.get("scope") or "self")
                remote_blind = ("" if scope == "self" else
                                " " + frame_language.text('forge.reconcile.remote_blind',
                                                          scope=scope))
                trace_line = _last_trace_line(task_id)
                recap = (
                    frame_language.text('forge.reconcile.lost_quiet',
                                        created=f"{task.get('created')}",
                                        hours=f"{quiet_for / 3600:.1f}",
                                        goal=str(task.get('goal') or '')[:200])
                    + f" {_root_state_line(task)} "
                    + (trace_line + " " if trace_line else "")
                    + frame_language.text('forge.reconcile.lost_note',
                                          threshold=f"{TASK_ABANDONED_SEC / 3600:.0f}")
                    + remote_blind)
                # ⚠ 27.07, находка ревью. Ключ был `forge:<id>:task` — один на задачу
                # НАВСЕГДА. Юнит завершается ровно раз, и для него это верно; задача же
                # теряется многократно: потерялась → разбудила → она сделала ход (задача
                # снова active) → бросила опять. Второе событие ложилось в журнал с тем же
                # ключом, `core/events.undelivered` пропускало его как доставленное (ключ
                # живёт в delivered, пока журнал не сожмётся, — на проде недели), а лог
                # рапортовал «ярлык lost + пробуждение». То есть ровно тот класс, ради
                # которого жнец и написан: её намерение пропадает молча, и мы при этом
                # утверждаем обратное. Ключ поколенческий: своя потеря — своё пробуждение.
                lost_count = int(task.get("lost_count") or 0) + 1
                payload = core_subagents.normalize(
                    task_id, "task",
                    {"status": "lost", "role": "task", "finished": _now(), "result": recap,
                     "error": frame_language.text('forge.reconcile.lost_error',
                                                  hours=f"{quiet_for / 3600:.1f}")},
                    request={"created": str(task.get("created") or "")},
                    task=task, unit_dir=str(_task_dir(task_id)))
                core_events.emit("subagent_result", "forge", payload=payload,
                                 dedup_key=core_subagents.event_key(task_id, "task",
                                                                    suffix=f"lost{lost_count}"))
                _event(task_id, "task_lost", quiet_hours=round(quiet_for / 3600, 2),
                       lost_count=lost_count,
                       summary=frame_language.text('forge.reconcile.lost_event',
                                                   hours=f"{quiet_for / 3600:.1f}"))
                task["status"] = "lost"
                task["lost_reason"] = recap
                task["lost_count"] = lost_count
                _save_task(task)
                woken += 1
                log.info("forge-жнец: задача %s без следов %.1fч — ярлык lost + пробуждение "
                         "(потеря №%d)", task_id, quiet_for / 3600, lost_count)
        except Exception:
            log.debug("жнец: задача %s пропущена", path, exc_info=True)
    return woken


# ─── Глаз на чужой репозиторий ────────────────────────────────────────────────
# ⚠ 28.07. 26.07 она аудитировала замороженный SHA 107fca05 репозитория собеседника, а 27.07
# он выложил поверх ed288276 — дословно два из трёх её требований. Она об этом НЕ ЗНАЛА
# и ждала, пока скажут словами: окна в чужой репозиторий у неё не было вовсе, каждый
# взгляд на чужую работу — разовый клон во временный каталог по случаю.
#
# Здесь появляется сам взгляд. Наблюдение ставится за репозиторием, который она НАЗВАЛА
# САМА в цели coding-задачи (её слова — не гадание о том, что ей интересно), спрашивает
# один только HEAD (`git ls-remote`, без клона, без записи, без кредов) и живёт дольше
# задачи: в живом случае сдвиг пришёл назавтра после finish, и наблюдение, умирающее
# вместе с задачей, не показало бы ровно того, ради чего затевалось.
#
# Сдвиг HEAD — ФАКТ, а не приказ действовать: ничего не качается, не мержится, не
# решается за неё. Своего будильника здесь нет — факт едет её же `kind=wake`.
_UPSTREAMS = STATE_DIR / "upstreams.json"
# Снятые наблюдения (ссылка оказалась не репозиторием). Держим отдельно ровно затем,
# чтобы обход не поднимал их из СТАРЫХ задач по кругу — и чтобы это не превратилось в
# запрет: если она назовёт тот же адрес в НОВОЙ задаче, наблюдение встаёт снова, а
# запись о снятии стирается. Отказ помнить — не то же самое, что отказ слушать.
_UPSTREAMS_RETIRED = STATE_DIR / "upstreams_retired.json"
_UPSTREAM_STATE = {"ts": 0.0}
# Как часто вообще спрашивать remote. Такт РЕДКИЙ намеренно: у неё уже есть часы и
# пробуждения, а чужой push не становится правдивее оттого, что о нём узнали на 20
# минут раньше. 0 = наблюдение выключено целиком (и об этом громко в лог).
UPSTREAM_CHECK_SEC = _env_sec("PRAXIS_FORGE_UPSTREAM_MIN", 30.0, scale=60.0)
# Сколько ждать ответа remote. 0 = без предела (дом читает 0 как «не применять», см. _env_sec).
UPSTREAM_PROBE_SEC = _env_sec("PRAXIS_FORGE_UPSTREAM_PROBE_SEC", 20.0)
# Сколько один обход вправе занимать целиком. Двенадцать молчащих remote по 20с — это
# четыре минуты занятого потока реконсайлера, то есть задержка контура её субагентов.
# За бюджетом обход не бросает наблюдения, а откладывает их на следующий такт, и первыми
# идут самые давно не спрошенные — иначе хвост списка не проверялся бы никогда.
UPSTREAM_PASS_SEC = _env_sec("PRAXIS_FORGE_UPSTREAM_PASS_SEC", 60.0)
# Сколько наблюдение может быть СЛЕПЫМ, прежде чем сказать ей об этом вслух. «Я не могу
# спросить» и «ничего не менялось» — разные факты, и молчать вторым о первом значит врать.
UPSTREAM_BLIND_SEC = _env_sec("PRAXIS_FORGE_UPSTREAM_BLIND_H", 24.0, scale=3600.0)
# Потолок числа наблюдений (вытесняется самое давно не тронутое). Не запрет: столько
# сетевых вопросов раз в такт, а вытеснение названо вслух в ответе на старте задачи.
UPSTREAM_KEEP = int(_env_sec("PRAXIS_FORGE_UPSTREAM_KEEP", 12.0))
# Сколько раз подряд ссылке дозволено НЕ ответить как git-репозиторий, прежде чем
# наблюдение снимется. Нужно ровно затем, чтобы обычная ссылка в цели (26.07 в цели
# стоял свадебный сайт) не осела вечным слепым наблюдением; базлайна у такой ссылки
# не было ни разу, снятие ничего не теряет, и оно записывается в след задачи.
_UPSTREAM_ARM_TRIES = 3

_GIT_URL_RE = re.compile(
    # `(?:[^/@\s]+@)?` — не «поддержка кредов», а ровно наоборот: ссылку с логином и
    # токеном надо СНАЧАЛА узнать, чтобы вырезать из неё эту часть (иначе она просто
    # не разбиралась бы как git-адрес и токен уехал бы дальше в целости).
    r"(?:https?://(?:[^/@\s]+@)?|ssh://[^/@\s]+@|git@)[\w.\-]+(?::\d+)?[/:][\w.\-~]+"
    r"(?:/[\w.\-~]+)+",
    re.IGNORECASE)
_FULL_SHA_RE = re.compile(r"\b[0-9a-f]{40}\b")
# `(?!git@)` — «git@» это не кред, а обычай ssh-адреса (ключ, не пароль): срезать его
# значило бы ломать рабочий адрес ради вида безопасности.
_USERINFO_RE = re.compile(r"(?<=://)(?!git@)[^/@\s]+@")


def _mask_userinfo(text: str) -> str:
    """Ни логин, ни токен из ссылки не имеют права осесть в реестре, логе или её кадре.
    Единственный твёрдый рельс этого дома — креды не текут; ссылка в цели их несёт легко."""
    return _USERINFO_RE.sub("", str(text or ""))


def _upstream_urls(text: str) -> list[tuple[str, str]]:
    """(url без userinfo, ключ host/owner/repo) для каждой git-ссылки в тексте.

    Хвостовая пунктуация режется намеренно: в живой цели 26.07 ссылка кончалась точкой
    («…/papertrade-lab.»), и без этого наблюдение встало бы за несуществующий репозиторий."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in _GIT_URL_RE.findall(str(text or "")):
        url = _mask_userinfo(str(raw).strip().rstrip(".,;:!?)]}>\"'»"))
        if url.lower().endswith(".git"):
            url = url[:-4]
        scp = "://" not in url          # git@host:owner/repo — двоеточие тут разделитель
        # userinfo уже срезан маской выше, поэтому здесь снимается только схема
        body = re.sub(r"^(?:[a-z][a-z0-9+.\-]*://|git@)", "", url, flags=re.IGNORECASE)
        if scp:
            body = body.replace(":", "/", 1)
        else:
            # …а в https порт остаётся портом: host:8443/owner/repo — это три части,
            # а не четыре, иначе ключ наблюдения указывал бы на несуществующий адрес.
            body = re.sub(r"^([^/]+?):\d+", r"\1", body)
        parts = [p for p in body.split("/") if p]
        if len(parts) < 3:      # host + владелец + имя: меньше — это не адрес репозитория
            continue
        key = "/".join(parts[:3]).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append((url, key))
    return out


def _clip_seen(text: str, limit: int) -> str:
    """Усечение, которое ВИДНО. Молчаливый срез читается как «тут текст и кончился» —
    в кадре пробуждения её же цель обрывалась на «Дать два независимых» без единого знака."""
    value = str(text or "")
    return value if len(value) <= limit else (
        value[:limit].rstrip()
        + frame_language.text('forge.upstream.clipped', count=f"{len(value) - limit}"))


# `known_source` is stored as one of these canonical (legacy Russian) markers, so the
# registry stays readable across language changes. Only the display is localized;
# an unknown stored value is shown exactly as recorded.
_KNOWN_SOURCE_KEYS = {
    "цель задачи": "forge.upstream.source.goal",
    "первый вопрос remote, не твой взгляд": "forge.upstream.source.first_probe",
    "сказано мной тебе": "forge.upstream.source.told",
}


def _known_source_label(value) -> str:
    raw = str(value or "")
    key = _KNOWN_SOURCE_KEYS.get(raw)
    return frame_language.text(key) if key else raw


# Реестр наблюдений трогают два потока: её ход (открыла задачу с репозиторием) и обход
# реконсайлера, который держит словарь в памяти ДЕСЯТКИ СЕКУНД, пока ходит в сеть. Без
# этого замка сценарий был живой: она открывает задачу, ей честно печатают «наблюдение
# поставлено», через секунду обход дописывает свой снимок и затирает запись — наблюдения
# нет, и об этом ей никто не скажет. Замок короткий (только диск); обход при записи не
# кладёт свой снимок целиком, а сливает по ключам (см. `_merge_upstreams`).
_UPSTREAMS_LOCK = threading.RLock()


def _load_upstreams() -> dict:
    with _UPSTREAMS_LOCK:
        data = _read_json(_UPSTREAMS, {})
    return data if isinstance(data, dict) else {}


def _save_upstreams(data: dict) -> None:
    with _UPSTREAMS_LOCK:
        try:
            _atomic_json(_UPSTREAMS, data)
        except Exception:
            log.debug("реестр наблюдений не записался", exc_info=True)


def _merge_upstreams(rows: dict, keys, dropped=()) -> None:
    """Записать поверх СВЕЖЕГО файла только те ключи, которые обход вправду трогал.

    Снимок обхода устарел уже к моменту записи: пока он спрашивал сеть, она могла поставить
    новое наблюдение своей рукой. Её жест старше нашего снимка — и он не имеет права
    исчезнуть из-за того, что мы дольше ходили."""
    keys = set(keys or ())
    dropped = set(dropped or ())
    with _UPSTREAMS_LOCK:
        live = _read_json(_UPSTREAMS, {})
        if not isinstance(live, dict):
            live = {}
        for key in keys:
            if key in rows:
                live[key] = rows[key]
        for key in dropped:
            live.pop(key, None)
        try:
            _atomic_json(_UPSTREAMS, live)
        except Exception:
            log.debug("реестр наблюдений не записался", exc_info=True)


def _load_retired() -> dict:
    data = _read_json(_UPSTREAMS_RETIRED, {})
    return data if isinstance(data, dict) else {}


def _arm_upstreams(task: dict, respect_retired: bool = False) -> int:
    """Поставить наблюдение за репозиториями, названными в цели задачи. -> сколько новых.

    Базлайн («что она видела») берётся из её же слов: если цель называет ровно один
    репозиторий и ровно один полный 40-символьный SHA — это он. В живом случае цель
    говорила «ровно frozen SHA 107fca05…», и только такой базлайн даёт правду «ты
    смотрела X, а сейчас там Y». Короткие SHA не берём: они неоднозначны, а выдать
    догадку за то, что она видела, — та же ложь, только вежливая.
    """
    if UPSTREAM_KEEP <= 0 or UPSTREAM_CHECK_SEC <= 0:
        return 0
    if not isinstance(task, dict):
        return 0
    text = f"{task.get('goal') or ''}\n{task.get('target') or ''}"
    found = _upstream_urls(text)
    if not found:
        return 0
    shas = _FULL_SHA_RE.findall(text.lower())
    baseline = shas[0] if (len(found) == 1 and len(shas) == 1) else ""
    task_id = str(task.get("id") or "")
    # Давность наблюдения меряем ЗАДАЧЕЙ, а не моментом обхода: иначе каждый обход
    # обновлял бы всем одинаковое «сейчас», и потолок вытеснял бы случайное.
    stamp = _wake_parse_iso(str(task.get("updated") or "")) or time.time()
    added = 0
    # Чтение-правка-запись целиком под замком: параллельный обход держит свой снимок
    # десятки секунд, и без этого её только что поставленное наблюдение затиралось.
    with _UPSTREAMS_LOCK:
        data = _load_upstreams()
        retired = _load_retired()
        for url, key in found:
            if key in retired:
                if respect_retired:
                    continue    # обход не поднимает снятое из старых задач по кругу
                # …но её новый жест сильнее прошлого снятия: она назвала этот адрес снова.
                retired.pop(key, None)
                _atomic_json(_UPSTREAMS_RETIRED, retired)
                log.info("forge-наблюдение за %s возвращено: названо в задаче %s", url,
                         task.get("id"))
            row = data.get(key)
            if isinstance(row, dict):
                ids = [x for x in (row.get("tasks") or []) if isinstance(x, str)]
                if task_id and task_id not in ids:
                    ids.append(task_id)
                row["tasks"] = ids[-8:]
                row["touched_at"] = max(float(row.get("touched_at") or 0.0), stamp)
                continue
            data[key] = {
                "url": url, "key": key,
                # known_head — последний SHA, о котором она ЗНАЕТ: увиденный ею самой либо
                # тот, о котором ей уже сказали. Пустой = базлайна ещё нет, и заявлять
                # сдвиг не от чего (первая удачная проверка просто запишет точку отсчёта).
                "known_head": baseline, "known_source": "цель задачи" if baseline else "",
                "head": "", "tasks": [task_id] if task_id else [],
                # Цель копируется в кадр пробуждения, поэтому маска нужна и здесь: адрес
                # мы почистили, а та же ссылка целиком лежала в тексте цели рядом.
                "goal": _clip_seen(_mask_userinfo(str(task.get("goal") or "")), 200),
                "armed_at": _now(), "touched_at": stamp, "checked_at": "",
                "fail_streak": 0, "error": "", "blind_since": "", "blind_told": False,
                "moves": 0, "last_move_at": "",
            }
            added += 1
        if added:
            _evict_upstreams(data, task_id=task_id)
        _save_upstreams(data)
    return added


def _evict_upstreams(data: dict, task_id: str = "") -> list[str]:
    """Вытеснить самые давно не тронутые сверх потолка. -> что снято (называется вслух).

    ⚠ Снятие писалось только в контейнерный лог, куда она не смотрит: после вытеснения
    `_upstream_note` для той задачи возвращал ПУСТО, и отличить «наблюдаю, сдвигов нет»
    от «за этим репозиторием я больше не слежу» было нечем. Закон 2 наизнанку: предел
    применён и назван оператору, а не ей. Теперь снятие идёт следом в задачу — туда, где
    она читает про эту работу."""
    if len(data) <= UPSTREAM_KEEP:
        return []
    order = sorted(data, key=lambda k: float((data.get(k) or {}).get("touched_at") or 0.0))
    dropped = order[:len(data) - UPSTREAM_KEEP]
    for key in dropped:
        row = data.pop(key, None) or {}
        for tid in {*(row.get("tasks") or []), *( [task_id] if task_id else [] )}:
            _upstream_trail(str(tid), "upstream_evicted",
                            frame_language.text('forge.upstream.evicted',
                                                url=f"{row.get('url') or key}",
                                                keep=f"{UPSTREAM_KEEP}"))
    log.info("forge-наблюдения: потолок %d (PRAXIS_FORGE_UPSTREAM_KEEP) — сняты самые "
             "давние: %s", UPSTREAM_KEEP, ", ".join(dropped))
    return dropped


@frame_language.pinned
def _upstream_note(task: dict) -> str:
    """Строка про наблюдения ЭТОЙ задачи — в ориентировку и в статус. Чистое чтение."""
    if not isinstance(task, dict):
        return ""
    task_id = str(task.get("id") or "")
    rows = [r for r in _load_upstreams().values()
            if isinstance(r, dict) and task_id and task_id in (r.get("tasks") or [])]
    if not rows:
        return ""
    lines = []
    for row in rows:
        known = str(row.get("known_head") or "")
        head = str(row.get("head") or "")
        if not known:
            where = frame_language.text('forge.support.7')
        elif head and head != known:
            where = (frame_language.text('forge.support.9', v1=f'{known[:8]}', v3=f'{head[:8]}', v5=f"{row.get('last_move_at') or frame_language.text('forge.support.10')}"))
        else:
            # Откуда взялась точка отсчёта — часть правды: «ты это видела» и «я тебе про
            # это сказала» разные вещи, и через неделю их уже не различить по памяти.
            src = _known_source_label(row.get("known_source"))
            where = (frame_language.text('forge.support.11', v1=f'{known[:8]}') + (f" ({src}" if src else " (")
                     + (frame_language.text('forge.support.12', v1=f"{row.get('checked_at')}") if row.get("checked_at")
                        else "") + ")").replace(" ()", "")
        blind = (frame_language.text('forge.support.8', v1=f"{row.get('blind_since')}", v3=f"{row.get('error')}")
                 if row.get("blind_since") else "")
        lines.append(f"- {row.get('url')}: {where}{blind}")
    return (frame_language.text('forge.support.6', v1=f'{UPSTREAM_CHECK_SEC / 60:.0f}', v3=f'{UPSTREAM_KEEP}') + "\n".join(lines))


def _ls_remote_head(url: str) -> tuple[str, str]:
    """HEAD чужого репозитория одним сетевым вопросом, без клона. -> (sha, ошибка).

    Кредов не подставляем и подставить не даём: приватный репозиторий обязан отказать
    сразу, а не повиснуть на приглашении ввести пароль (и не утащить чужой токен из
    окружения в чужую сеть)."""
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "GCM_INTERACTIVE": "never",
        "GIT_SSH_COMMAND": "ssh -oBatchMode=yes -oStrictHostKeyChecking=accept-new",
    })
    try:
        r = subprocess.run(["git", "ls-remote", "--quiet", str(url), "HEAD"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=(UPSTREAM_PROBE_SEC or None), env=env)
    except subprocess.TimeoutExpired:
        return "", frame_language.text('forge.upstream.probe_timeout',
                                       seconds=f"{UPSTREAM_PROBE_SEC:.0f}")
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"
    if r.returncode != 0:
        tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
        # Raw git stderr stays exact; only our own placeholder is localized.
        return "", _mask_userinfo(tail[0] if tail else
                                  frame_language.text('forge.upstream.probe_silent'))[:200]
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "HEAD" and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
            return parts[0], ""
    return "", frame_language.text('forge.upstream.probe_no_head')


def _arm_upstreams_from_tasks() -> int:
    """Догнать наблюдениями уже открытые задачи (свежие — первыми). -> сколько новых.

    Без этого на проде глаз открылся бы только со СЛЕДУЮЩЕЙ задачи, а живой случай —
    ровно в уже закрытой: hcode-f12f3f11, аудит репозитория собеседника от 26.07."""
    if not TASKS_DIR.is_dir():
        return 0
    rows = []
    for path in TASKS_DIR.glob("*/task.json"):
        task = _read_json(path)
        if isinstance(task, dict):
            rows.append(task)
    # Свежие задачи первыми: если репозиториев больше потолка, под наблюдением остаётся
    # то, чем она занималась позже, а не то, что случайно оказалось первым в glob.
    rows.sort(key=lambda t: str(t.get("updated") or ""), reverse=True)
    added = 0
    for task in rows:
        added += _arm_upstreams(task, respect_retired=True)
        if len(_load_upstreams()) >= UPSTREAM_KEEP:
            break
    return added


@frame_language.pinned
def _upstream_wake_text(moved: list[dict], blind: list[dict]) -> str:
    """Кадр факта. Ни одного глагола действия: увидела ≠ пошла проверять."""
    head = frame_language.text('forge.upstream.wake_head')
    lines = []
    for row in moved:
        known = str(row.get("known_head") or "")
        known_src = _known_source_label(row.get("known_source"))
        lines.append(frame_language.text(
            'forge.upstream.wake_moved', url=f"{row.get('url')}", known=known[:8] or '—',
            source=(f" ({known_src})" if known_src else ""),
            head=str(row.get('head') or '')[:8], at=f"{row.get('checked_at')}"))
        goal = " ".join(str(row.get("goal") or "").split())
        if goal:
            lines.append("   " + frame_language.text(
                'forge.upstream.wake_goal', tasks=', '.join(row.get('tasks') or []) or '—',
                goal=_clip_seen(goal, 160)))
        lines.append("   " + frame_language.text('forge.upstream.wake_commits'))
    for row in blind:
        lines.append(frame_language.text(
            'forge.upstream.wake_blind', url=f"{row.get('url')}",
            since=f"{row.get('blind_since')}", error=f"{row.get('error')}",
            known=str(row.get('known_head') or '—')[:8]))
    tail = frame_language.text(
        'forge.upstream.wake_tail', interval=f"{UPSTREAM_CHECK_SEC / 60:.0f}",
        probe=f"{UPSTREAM_PROBE_SEC:.0f}", keep=f"{UPSTREAM_KEEP}",
        budget=f"{UPSTREAM_PASS_SEC:.0f}", blind=f"{UPSTREAM_BLIND_SEC / 3600:.0f}")
    return "\n".join([head, *lines, tail])


@frame_language.pinned
def check_upstreams(force: bool = False) -> int:
    """Один обход наблюдений: спросить HEAD, сдвиг — фактом в её пробуждение.
    -> сколько фактов отдано (сдвиги + впервые названная слепота).

    Никакого своего будильника: факт едет её же `kind=wake` (`tasks.add`), тем самым,
    которым она будит себя сама. Пока пробуждение не поставлено, точка отсчёта НЕ
    двигается — упавший ход не имеет права съесть сдвиг молча."""
    if UPSTREAM_CHECK_SEC <= 0:
        log.info("forge: наблюдение за чужими репозиториями ВЫКЛЮЧЕНО "
                 "(PRAXIS_FORGE_UPSTREAM_MIN=0) — сдвиг HEAD она не увидит")
        return 0
    if UPSTREAM_KEEP <= 0:
        log.info("forge: наблюдений держать не велено (PRAXIS_FORGE_UPSTREAM_KEEP=0) — "
                 "глаз на чужой репозиторий выключен")
        return 0
    now = time.time()
    if not force and now - _UPSTREAM_STATE["ts"] < UPSTREAM_CHECK_SEC:
        return 0
    _UPSTREAM_STATE["ts"] = now
    _arm_upstreams_from_tasks()
    data = _load_upstreams()
    if not data:
        return 0
    moved: list[dict] = []
    blind: list[dict] = []
    dropped: list[tuple[str, dict]] = []
    # Самые давно не спрошенные — первыми: бюджет обхода не должен превращаться в
    # «хвост списка не проверяется никогда».
    order = sorted(data, key=lambda k: str((data.get(k) or {}).get("checked_at") or ""))
    # Бюджет считается от начала ОПРОСА, а не всего обхода: постановка наблюдений — это
    # чтение диска, и съеденный ею бюджет означал бы «глаза нет вовсе». По той же причине
    # первый вопрос задаётся всегда: бюджет откладывает хвост, а не отменяет наблюдение.
    probe_start = time.time()
    probed = deferred = 0
    # Какие ключи обход вправду трогал: писать обратно будем ТОЛЬКО их, а не весь
    # устаревший снимок (её наблюдение, поставленное во время обхода, должно выжить).
    touched: set[str] = set()
    for key in order:
        row = data.get(key)
        if not isinstance(row, dict):
            touched.add(key)
            data.pop(key, None)
            continue
        # Бюджет учитывает ещё не заданный вопрос: он проверялся ПЕРЕД пробой, а проба
        # ждёт ответа до UPSTREAM_PROBE_SEC — обход честно назывался «не больше 60с» и
        # занимал поток реконсайлера до 80. Названный предел обязан быть правдой.
        if (probed and UPSTREAM_PASS_SEC > 0
                and time.time() - probe_start + max(0.0, UPSTREAM_PROBE_SEC)
                >= UPSTREAM_PASS_SEC):
            deferred += 1
            continue
        probed += 1
        touched.add(key)
        sha, err = _ls_remote_head(str(row.get("url") or ""))
        row["checked_at"] = _now()
        if not sha:
            row["fail_streak"] = int(row.get("fail_streak") or 0) + 1
            row["error"] = err
            if not row.get("known_head") and row["fail_streak"] >= _UPSTREAM_ARM_TRIES:
                # Точки отсчёта не было ни разу: это не «репозиторий пропал», а «ссылка
                # не была репозиторием». Снимаем и говорим об этом в след задачи.
                dropped.append((key, row))
                data.pop(key, None)
                continue
            if not row.get("blind_since"):
                row["blind_since"] = _now()
            if (row.get("known_head") and not row.get("blind_told")
                    and UPSTREAM_BLIND_SEC > 0
                    and now - _wake_parse_iso(row["blind_since"]) >= UPSTREAM_BLIND_SEC):
                blind.append(dict(row))
            continue
        row["fail_streak"], row["error"] = 0, ""
        row["blind_since"], row["blind_told"] = "", False
        row["head"] = sha
        if not row.get("known_head"):
            # Первая удачная проверка — только точка отсчёта. Заявить сдвиг «из ниоткуда»
            # значило бы выдать собственное незнание за её новость.
            row["known_head"] = sha
            row["known_source"] = "первый вопрос remote, не твой взгляд"
            continue
        if sha != row["known_head"]:
            row["moves"] = int(row.get("moves") or 0) + 1
            row["last_move_at"] = row["checked_at"]
            moved.append(dict(row))
    if deferred:
        log.info("forge-наблюдения: обход занял бюджет %.0fс (PRAXIS_FORGE_UPSTREAM_PASS_SEC) "
                 "— %d наблюдений спрошу следующим тактом, они не забыты",
                 UPSTREAM_PASS_SEC, deferred)
    if dropped:
        retired = _load_retired()
        for key, row in dropped:
            retired[key] = {"url": row.get("url"), "at": _now(),
                            "reason": frame_language.text(
                                'forge.upstream.retired_not_git',
                                tries=f"{_UPSTREAM_ARM_TRIES}", error=f"{row.get('error')}")}
        try:
            _atomic_json(_UPSTREAMS_RETIRED, retired)
        except Exception:
            log.debug("список снятых наблюдений не записался", exc_info=True)
    for key, row in dropped:
        log.info("forge-наблюдение снято: %s не ответил как git-репозиторий %d раза подряд "
                 "(%s)", row.get("url"), _UPSTREAM_ARM_TRIES, row.get("error"))
        for task_id in (row.get("tasks") or []):
            _upstream_trail(str(task_id), "upstream_dropped",
                            frame_language.text('forge.upstream.dropped',
                                                url=f"{row.get('url')}",
                                                tries=f"{_UPSTREAM_ARM_TRIES}",
                                                error=f"{row.get('error')}"))
    if not moved and not blind:
        _merge_upstreams(data, touched, {k for k, _ in dropped})
        return 0
    told = _hand_upstreams_to_wake(moved, blind)
    if told:
        # Точку отсчёта двигаем ТОЛЬКО после того, как пробуждение вправду поставлено.
        for row in moved:
            live = data.get(str(row.get("key") or ""))
            if isinstance(live, dict) and live.get("head"):
                live["known_head"] = live["head"]
                live["known_source"] = "сказано мной тебе"
        for row in blind:
            live = data.get(str(row.get("key") or ""))
            if isinstance(live, dict):
                live["blind_told"] = True
        for row in moved:
            for task_id in (row.get("tasks") or []):
                _upstream_trail(str(task_id), "upstream_moved",
                                frame_language.text('forge.upstream.moved_trail',
                                                    url=f"{row.get('url')}",
                                                    old=str(row.get('known_head') or '')[:8],
                                                    new=str(row.get('head') or '')[:8]))
    _merge_upstreams(data, touched, {k for k, _ in dropped})
    return (len(moved) + len(blind)) if told else 0


def _upstream_trail(task_id: str, kind: str, summary: str) -> None:
    """След в журнале задачи — но не воскрешение её. `_event` снимает ярлык «потеряна из
    виду» первым же событием: для ЕЁ действия это правда, для чужого push — нет."""
    try:
        task = get(task_id)
        if not isinstance(task, dict) or task.get("status") == "lost":
            return
        _event(task_id, kind, summary=summary)
    except Exception:
        log.debug("след наблюдения по задаче %s не записался", task_id, exc_info=True)


def _hand_upstreams_to_wake(moved: list[dict], blind: list[dict]) -> bool:
    """Отдать факт её собственному будильнику. -> поставлено ли пробуждение."""
    if not moved and not blind:
        return False
    try:
        import tasks as _tasks
        _tasks.add("wake", _upstream_wake_text(moved, blind), when="in 0m", author="praxis")
    except Exception:
        log.warning("сдвиг upstream не удалось отдать пробуждению — точку отсчёта не "
                    "двигаю, повторю на следующем обходе", exc_info=True)
        return False
    log.info("forge-наблюдение: сдвигов %d, впервые названной слепоты %d → её kind=wake",
             len(moved), len(blind))
    return True


@frame_language.pinned
def upstream_line() -> str:
    """Коротко о наблюдениях — только когда есть НЕОТДАННОЕ (сдвиг или слепота).
    Постоянной строки нет намеренно: она сделала бы forge «активным» в её блоке
    состояния навсегда."""
    rows = [r for r in _load_upstreams().values() if isinstance(r, dict)]
    # Именно НЕОТДАННОЕ: сказанное однажды уходит отсюда, иначе одно слепое наблюдение
    # держало бы forge «активным» в её блоке состояния вечно. Сказанное живёт дальше в
    # `_upstream_note` — там, где она смотрит на саму задачу.
    # ⚠ Слепота попадала сюда ПЕРВЫМ же неудачным ответом, хотя кадр пробуждения честно
    # обещает «про слепоту говорю через 24ч»: один сетевой сбой на github вешал строку
    # «не могу спросить» в её блок состояния на целые сутки. Порог здесь тот же, что в
    # check_upstreams, — иначе обещание и поведение расходятся.
    now = time.time()

    def _blind_pending(row: dict) -> bool:
        since = str(row.get("blind_since") or "")
        if not since or row.get("blind_told") or UPSTREAM_BLIND_SEC <= 0:
            return False
        return (now - _wake_parse_iso(since)) >= UPSTREAM_BLIND_SEC

    pending = [r for r in rows
               if (r.get("head") and r.get("known_head") and r["head"] != r["known_head"])
               or _blind_pending(r)]
    if not pending:
        return ""
    parts = []
    for row in pending[:3]:
        if row.get("blind_since"):
            parts.append(frame_language.text('forge.overview.28', v0=f"{row.get('key')}", v2=f"{row.get('blind_since')}"))
        else:
            parts.append(f"{row.get('key')} {str(row.get('known_head') or '')[:8]}→"
                         f"{str(row.get('head') or '')[:8]}")
    return frame_language.text('forge.overview.27', v1=f'{len(rows)}') + "; ".join(parts)


@frame_language.pinned
def _upstream_row_line(row: dict) -> str:
    known = str(row.get("known_head") or "")
    head = str(row.get("head") or "")
    if not known:
        state = frame_language.text('forge.overview.30')
    elif head and head != known:
        state = (frame_language.text('forge.overview.32', v1=f'{known[:8]}', v3=f'{head[:8]}', v5=f"{row.get('last_move_at') or frame_language.text('forge.overview.35')}"))
    else:
        state = frame_language.text('forge.overview.33', v1=f'{known[:8]}', v3=f"{_known_source_label(row.get('known_source')) or frame_language.text('forge.overview.36')}")
    blind = (frame_language.text('forge.overview.31', v1=f"{row.get('blind_since')}", v3=f"{row.get('error')}")
             if row.get("blind_since") else "")
    tasks = ", ".join(row.get("tasks") or []) or "—"
    return (frame_language.text('forge.overview.29', v1=f"{row.get('url')}", v3=f'{state}', v4=f'{blind}', v6=f'{tasks}', v8=f"{row.get('checked_at') or frame_language.text('forge.overview.34')}"))


@frame_language.pinned
def upstream_lever(action: str, task_id: str = "", arg: str = "") -> str:
    """Её рука на наблюдении: перечислить | поставить | СНЯТЬ. -> что сказать ей.

    ⚠ 28.07, находка ревью. Наблюдение вставало САМО за любой git-ссылкой в цели любой
    задачи, ретроспективно по всему архиву, ходило в сеть каждые полчаса и САМО ставило
    ей kind=wake — а рычага у неё не было ни одного: ни перечислить, ни снять. То есть
    «дать глаз» превратилось бы в «завести за неё будильник, который она не выключает».
    Снятое кладётся в тот же `upstreams_retired.json`, что и снятое по трём неудачам:
    иначе ближайший обход поднял бы наблюдение обратно из старой цели, и её решение
    молча откатилось бы. Названный ею адрес всегда сильнее прошлого снятия.
    """
    action = str(action or "").strip().lower()
    arg = str(arg or "").strip()
    if UPSTREAM_CHECK_SEC <= 0 or UPSTREAM_KEEP <= 0:
        return frame_language.text('forge.upstream.disabled')
    if action == "watching":
        rows = [r for r in _load_upstreams().values() if isinstance(r, dict)]
        retired = _load_retired()
        head = frame_language.text('forge.upstream.watching_head', count=f"{len(rows)}",
                                   keep=f"{UPSTREAM_KEEP}",
                                   interval=f"{UPSTREAM_CHECK_SEC / 60:.0f}")
        body = [_upstream_row_line(r) for r in sorted(
            rows, key=lambda r: str(r.get("url") or ""))] or [
            frame_language.text('forge.upstream.watching_none')]
        # A stored retirement reason is recorded prose and is shown exactly.
        tail = ([frame_language.text(
            'forge.upstream.watching_retired',
            rows=", ".join(f"{v.get('url') or k} — "
                           f"{v.get('reason') or frame_language.text('forge.upstream.retired_default')}"
                           for k, v in retired.items()))] if retired else [])
        return "\n".join([head, *body, *tail])
    if action in ("watch", "unwatch"):
        found = _upstream_urls(arg)
        if not found:
            return frame_language.text('forge.upstream.no_url', arg=arg or '—')
        if action == "watch":
            task = get(task_id) if task_id else None
            # Базлайн берётся из её слов ровно так же, как из цели задачи: полный SHA
            # рядом с одним адресом — это «что она видела», короткий — догадка, а
            # догадку выдавать за её взгляд нельзя.
            pseudo = {"id": str(task_id or ""), "goal": arg,
                      "updated": (task or {}).get("updated") or _now()}
            added = _arm_upstreams(pseudo, respect_retired=False)
            urls = ", ".join(u for u, _ in found)
            state = (frame_language.text('forge.upstream.watch_new', count=f"{added}")
                     if added else frame_language.text('forge.upstream.watch_existing'))
            return frame_language.text('forge.upstream.watch_added', urls=urls, state=state,
                                       interval=f"{UPSTREAM_CHECK_SEC / 60:.0f}")
        gone, missing = [], []
        with _UPSTREAMS_LOCK:
            data = _load_upstreams()
            retired = _load_retired()
            for url, key in found:
                row = data.pop(key, None)
                if row is None:
                    missing.append(url)
                    continue
                retired[key] = {"url": row.get("url") or url, "at": _now(),
                                "reason": frame_language.text('forge.upstream.unwatch_reason')}
                gone.append(url)
            if gone:
                _save_upstreams(data)
                try:
                    _atomic_json(_UPSTREAMS_RETIRED, retired)
                except Exception:
                    log.debug("список снятых наблюдений не записался", exc_info=True)
        for url, key in found:
            if url in gone:
                log.info("forge-наблюдение снято её рукой: %s", url)
        parts = []
        if gone:
            parts.append(frame_language.text('forge.upstream.unwatched', urls=', '.join(gone)))
        if missing:
            parts.append(frame_language.text('forge.upstream.not_watched',
                                             urls=', '.join(missing)))
        return " ".join(parts)
    return frame_language.text('forge.upstream.actions')


def task_origin(task_id: str) -> str:
    """Тред-заказчик задачи (conversation-id/селектор) или ''. Для наррации и
    forge_event: куда рассказывать про ЭТУ работу."""
    try:
        task = _read_json(_task_dir(str(task_id)) / "task.json", {}) or {}
        return str(task.get("origin_chat") or "")
    except Exception:
        return ""


def _task_run_context(task_id: str) -> dict:
    """Capture the server-bound origin before detached workers lose ContextVars.

    Never infer a principal from an origin chat (groups are not people). Legacy
    tasks without a captured context stay unattributed when resumed unbound.
    """
    from dataclasses import replace
    import run_context

    context = run_context.current_run()
    return replace(context, forge_task_id=task_id).to_dict() if context else {}


@frame_language.pinned
def _worker_slots(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(frame_language.text('mesh.cap'))
    return value


class TaskStartReply(str):
    """Successful durable task creation; display text is never parsed for admission."""
    def __new__(cls, text, task_id):
        value = super().__new__(cls, text)
        value.task_id = task_id
        return value


@frame_language.pinned
def start(goal: str, target: str = "self", isolation: str = "auto",
          priority: str = "normal", origin_chat: str = "",
          success_criteria: list[str] | None = None,
          verify_commands: list[str] | None = None,
          max_active_workers: int | None = DEFAULT_WORKERS, *, _linked=None, _on_start=None) -> str:
    """Open a durable coding task and return its factual orientation."""
    def decline(reason):
        # Only validation above _id is guaranteed not to allocate a task,
        # worktree or proposal. Unknown starts must retain the reservation.
        if _linked is not None:
            _linked[1]["pre_effect_refusal"] = True
        return reason

    goal = str(goal or "").strip()
    if not goal:
        return decline(frame_language.text('forge.io.5'))
    try:
        slots = None if max_active_workers is None else _worker_slots(max_active_workers)
    except (ValueError, TypeError) as exc:
        return decline(frame_language.text('forge.io.6', v1=f'{exc}'))
    source, label = _resolve_target(target)
    if source is None:
        return decline(frame_language.text('forge.io.7', v1=f'{label}'))
    isolation = str(isolation or "auto").strip().lower()
    if isolation not in {"auto", "worktree", "direct"}:
        return decline("isolation: auto | worktree | direct")

    task_id = _id("code")
    root = source
    source_git = _git_root(source)
    source_branch = (_git_text(source_git, "branch", "--show-current").strip()
                     if source_git else "")
    proposal_id = ""
    branch = ""
    cleanup = "none"
    worktree_root = ""
    isolation_note = ""      # почему изоляция вышла не такой, как просили — её право знать
    is_self = source == REPO.resolve() and label == "self"
    if is_self and isolation != "direct":
        proposal = selfdev.begin(goal)
        if not proposal.get("ok"):
            return frame_language.text('forge.io.8', v1=f"{proposal.get('msg') or frame_language.text('forge.io.9')}")
        proposal_id = str(proposal["id"])
        root = Path(proposal["path"]).resolve()
        branch = f"proposal/{proposal_id}"
        cleanup = "selfdev"
        worktree_root = str(root)
        isolation = "proposal-worktree"
    elif isolation == "worktree" or (isolation == "auto" and _git_root(source) is not None):
        git = _git_root(source)
        if git is not None:
            try:
                subdir = source.relative_to(git)
            except ValueError:
                subdir = Path(".")
            # Спрашиваем ДО чекаута: он на этом репозитории стоит 350 файлов и секунды,
            # а ответ известен заранее. Пост-проверка ниже остаётся — она ловит причины,
            # которых мы не предвидели.
            isolation_note = _worktree_would_miss(git, subdir)
            if isolation_note:
                isolation = "direct"
            else:
                wt = (BASE / "workspace" / ".forge-worktrees" / task_id).resolve()
                wt.parent.mkdir(parents=True, exist_ok=True)
                branch = f"forge/{task_id}"
                try:
                    r = _run(["git", "-C", str(git), "worktree", "add", "-b", branch,
                              str(wt), "HEAD"], timeout=60)
                except Exception as exc:
                    return frame_language.text('forge.io.10', v1=f'{type(exc).__name__}', v3=f'{exc}')
                if r.returncode != 0:
                    return frame_language.text('forge.io.11', v1=f'{(r.stderr or r.stdout)[:500].strip()}')
                candidate = (wt / subdir).resolve()
                if candidate.is_dir():
                    root, cleanup, isolation = candidate, "git-worktree", "git-worktree"
                    worktree_root = str(wt)
                else:
                    # Чекаут состоялся, а подкаталога всё равно нет. Причина не та, что
                    # мы проверили — но исход тот же, и задача с мёртвым корнем не нужна
                    # никому. Убираем за собой и работаем прямо.
                    _run(["git", "-C", str(git), "worktree", "remove", "--force", str(wt)],
                         timeout=60)
                    _run(["git", "-C", str(git), "branch", "-D", branch], timeout=30)
                    branch, isolation = "", "direct"
                    isolation_note = (
                        frame_language.text('forge.io.12', v1=f'{subdir.as_posix()}'))
        else:
            isolation = "direct"
    else:
        isolation = "direct"

    git = _git_root(root)
    base_commit = _git_text(git, "rev-parse", "HEAD").splitlines()[0] if git else ""
    task = {
        "id": task_id, "goal": goal, "target": label, "source_root": str(source),
        "root": str(root), "isolation": isolation, "cleanup": cleanup,
        "proposal_id": proposal_id, "branch": branch, "base_commit": base_commit,
        "source_git": str(source_git) if source_git else "", "source_branch": source_branch,
        "worktree_root": worktree_root, "priority": _norm_priority(priority),
        # Молчаливой подмены изоляции не бывает: если попросили worktree, а вышло direct,
        # это стоит на задаче и попадает в ориентировку — читается до первой правки.
        "isolation_note": isolation_note,
        # 06.10, контракт задачи (PR oro/forge-contract-0610): явные критерии готовности
        # и команды проверки. Старые задачи без полей читаются как «контракта нет» —
        # оба поля task.get-геттеры терпят пустоту. Advisory-расписка, не гейт (закон 3).
        "success_criteria": [str(c).strip() for c in (success_criteria or []) if str(c).strip()],
        "verify_commands": [str(c).strip() for c in (verify_commands or []) if str(c).strip()],
        # PASS 30 Этап 2: тред-заказчик — для наррации по ходу и forge_event
        "origin_chat": str(origin_chat or ""),
        "max_active_workers": slots,
        "run_context": _task_run_context(task_id),
        "status": "active", "created": _now(), "updated": _now(),
    }
    if _linked is not None:
        import work_lifecycle
        work_lifecycle.stamp(task, _linked[0])
    _save_task(task)
    if _linked is not None:
        _linked[1]["root"] = task_id
    elif _on_start is not None:
        _on_start(task_id)
    _event(task_id, "task_started", target=label, root=str(root), isolation=isolation)
    _arm_upstreams(task)
    orientation = _orientation_text(task)
    (_task_dir(task_id) / "orientation.txt").write_text(orientation + "\n", encoding="utf-8")
    return TaskStartReply(orientation, task_id)


@frame_language.pinned
def start_host(goal: str, target: str, priority: str = "normal",
               origin_chat: str = "", max_active_workers: int | None = DEFAULT_WORKERS, *, _on_start=None) -> str:
    """Open a canonical Forge task whose execution backend is the root broker."""
    goal = str(goal or "").strip()
    target = str(target or "").strip()
    if not goal:
        return frame_language.text('forge.io.13')
    try:
        slots = None if max_active_workers is None else _worker_slots(max_active_workers)
    except (ValueError, TypeError) as exc:
        return frame_language.text('forge.io.14', v1=f'{exc}')
    if not target or not Path(target).is_absolute():
        return frame_language.text('forge.io.15')
    if not serverd_client.available():
        return frame_language.text('forge.io.16')
    probe = serverd_client.workspace_inspect_result(target, "orientation")
    if not probe.get("ok"):
        return frame_language.text('forge.io.17', v1=f"{probe.get('error')}")
    orientation = str(probe.get("text") or "")
    task_id = _id("hcode")
    task = {
        "id": task_id, "goal": goal, "target": target, "source_root": target,
        "root": target, "scope": "host", "backend": serverd_client.PROTOCOL,
        "root_binding": probe.get("root_binding") or {},
        "isolation": "host-direct", "cleanup": "none", "proposal_id": "", "branch": "",
        "base_commit": str(probe.get("head") or ""), "source_git": str(probe.get("git_root") or ""),
        "source_branch": "", "worktree_root": "", "priority": _norm_priority(priority),
        "origin_chat": str(origin_chat or ""),
        "max_active_workers": slots,
        "run_context": _task_run_context(task_id),
        "status": "active", "created": _now(), "updated": _now(),
    }
    _save_task(task)
    if _on_start is not None:
        _on_start(task_id)
    _event(task_id, "task_started", target=target, root=target, isolation="host-direct",
           backend=serverd_client.PROTOCOL)
    # Живой случай 26.07 был именно host-задачей: корень /tmp, а репозиторий собеседника —
    # только в её словах. Наблюдение берётся из цели, а не из корня.
    _arm_upstreams(task)
    orientation += _upstream_note(task)
    (_task_dir(task_id) / "orientation.txt").write_text(orientation + "\n", encoding="utf-8")
    return TaskStartReply(frame_language.text('forge.io.18', v1=f'{task_id}', v3=f'{goal}', v5=f'{orientation}'), task_id)


@frame_language.pinned
def start_windows(goal: str, target: str, priority: str = "normal",
                  origin_chat: str = "", max_active_workers: int | None = DEFAULT_WORKERS, *, _on_start=None) -> str:
    """Open a canonical Forge task whose execution backend is a Windows body."""
    from pathlib import PureWindowsPath

    goal = str(goal or "").strip()
    target = str(target or "").strip()
    if not goal:
        return frame_language.text('forge.io.19')
    try:
        slots = None if max_active_workers is None else _worker_slots(max_active_workers)
    except (ValueError, TypeError) as exc:
        return frame_language.text('forge.io.20', v1=f'{exc}')
    if not target or not PureWindowsPath(target).is_absolute():
        return frame_language.text('forge.io.21')
    if not body_client.available():
        return frame_language.text('forge.io.22')
    probe = body_client.workspace_inspect_result(target, "orientation")
    if not probe.get("ok"):
        return frame_language.text('forge.io.23', v1=f"{probe.get('error')}")
    orientation = str(probe.get("text") or "")
    task_id = _id("wcode")
    task = {
        "id": task_id, "goal": goal, "target": target, "source_root": target,
        "root": target, "scope": "windows", "device_id": body_client.device_id(),
        "backend": body_client.PROTOCOL, "isolation": "windows-direct", "cleanup": "none",
        "proposal_id": "", "branch": "", "base_commit": str(probe.get("head") or ""),
        "source_git": str(probe.get("git_root") or ""), "source_branch": "",
        "worktree_root": "", "priority": _norm_priority(priority),
        "origin_chat": str(origin_chat or ""),
        "max_active_workers": slots,
        "run_context": _task_run_context(task_id),
        "status": "active", "created": _now(), "updated": _now(),
    }
    _save_task(task)
    if _on_start is not None:
        _on_start(task_id)
    _event(task_id, "task_started", target=target, root=target, isolation="windows-direct",
           backend=body_client.PROTOCOL, device_id=body_client.device_id())
    _arm_upstreams(task)
    orientation += _upstream_note(task)
    (_task_dir(task_id) / "orientation.txt").write_text(orientation + "\n", encoding="utf-8")
    return TaskStartReply(frame_language.text('forge.io.24', v1=f'{task_id}', v3=f'{goal}', v5=f'{orientation}'), task_id)


def _remote_client(task: dict):
    if task.get("scope") == "host":
        return serverd_client
    if task.get("scope") == "windows":
        return body_client
    return None


@contextmanager
def _remote_observations(task: dict):
    """Pin the inspected host root or Windows device for this call only."""
    if task.get('scope') == 'host':
        with serverd_client.root_context(task.get('root_binding') or {}):
            yield
        return
    if task.get("scope") == "windows":
        with body_client.observation_context(task):
            yield
        return
    yield


@frame_language.pinned
def list_tasks(limit: int = 12) -> str:
    rows = []
    if TASKS_DIR.is_dir():
        for path in TASKS_DIR.glob("*/task.json"):
            task = _read_json(path)
            if isinstance(task, dict):
                rows.append(task)
    rows.sort(key=lambda x: x.get("updated", ""), reverse=True)
    if not rows:
        return frame_language.text('forge.io.25')
    return "\n".join(
        f"{t.get('id')} [{t.get('status')}] {t.get('goal')} · {t.get('root')}"
        for t in rows[:max(1, min(int(limit or 12), 50))]
    )


@frame_language.pinned
def _read_page(path: Path, root: Path, raw: bytes, *, start: int, end: int,
               start_char: int, expected_sha256: str, display_path: str = "") -> str:
    """Return an exact, source-bound UTF-8 slice that fits the worker's result budget.

    Offsets count Unicode code points within physical lines (including their newline).
    JSON is used so newlines and long-line continuation remain unambiguous. The
    source hash is over bytes, rather than decoded/re-encoded text.
    """
    digest = hashlib.sha256(raw).hexdigest()
    expected = str(expected_sha256 or "").strip().lower()
    if expected and expected != digest:
        return InspectReply(frame_language.text('forge.io.26', v1=f'{expected}', v3=f'{digest}'),
                            "refused")
    try:
        lines = raw.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return InspectReply(frame_language.text('forge.io.27', v0=f'{display_path or path.relative_to(root)}', v2=f'{len(raw)}', v4=f'{digest}'), "refused")
    s = max(1, int(start or 1))
    offset = int(start_char or 0)
    if offset < 0 or (offset and not expected):
        return InspectReply(frame_language.text('forge.io.28'), "refused")
    if s <= len(lines) and offset > len(lines[s - 1]):
        return InspectReply(frame_language.text('forge.io.29', v1=f'{offset}', v3=f'{s}', v5=f'{len(lines[s - 1])}'), "refused")
    if s > len(lines) and offset:
        return InspectReply(frame_language.text('forge.io.30', v1=f'{offset}', v3=f'{len(lines)}'), "refused")
    if s <= len(lines) and offset == len(lines[s - 1]):
        s, offset = s + 1, 0
    stop = min(len(lines), int(end or len(lines)))
    base = {"path": display_path or str(path.relative_to(root)), "sha256": digest,
            "start": s, "start_char": offset, "total_lines": len(lines),
            "requested_end": int(end or 0)}

    def make_page(text: str, next_line: int, next_offset: int) -> str:
        return json.dumps({**base, "text": text, "next_start": next_line,
                           "next_char": next_offset, "complete": next_line > len(lines),
                           "omitted_before": s > 1 or offset > 0,
                           "omitted_after": next_line <= len(lines)}, ensure_ascii=False)

    if s > stop:
        page = make_page("", s, 0)
        return page if len(page) <= 8000 else frame_language.text('forge.io.31')
    # Bound candidate material before JSON escaping; binary search handles control
    # characters (and quoted/backslash-heavy source) whose wire size is larger.
    chunks = []
    remaining = 7900
    for i in range(s - 1, stop):
        fragment = lines[i][offset if i == s - 1 else 0:]
        part = fragment[:remaining]
        chunks.append(part)
        remaining -= len(part)
        if remaining <= 0 or len(part) < len(fragment):
            break
    candidate = "".join(chunks)

    def cursor(count: int) -> tuple[int, int]:
        line_no, char_no, left = s, offset, count
        while line_no <= stop and left:
            available = len(lines[line_no - 1]) - char_no
            taken = min(left, available)
            char_no += taken
            left -= taken
            if char_no == len(lines[line_no - 1]):
                line_no, char_no = line_no + 1, 0
        return line_no, char_no

    low, high, best = 0, len(candidate), ""
    while low <= high:
        mid = (low + high) // 2
        line_no, char_no = cursor(mid)
        page = make_page(candidate[:mid], line_no, char_no)
        if len(page) <= 8000:
            best, low = page, mid + 1
        else:
            high = mid - 1
    if not best or (candidate and not json.loads(best)["text"]):
        return frame_language.text('forge.io.32')
    return best


class InspectReply(str):
    """Observation text that also names its outcome for the journal; callers still get a str.

    10.11: fs_ls/fs_search/coding_inspect on a task left `unknown` in the journal. Refusals are
    marked where they are returned; a remote backend or a lever stays `unknown` (not claimed ok).
    """
    def __new__(cls, text, outcome="ok"):
        value = super().__new__(cls, text)
        value.outcome = outcome
        return value


def noted(out, default: str = ""):
    """Journal an observation's own outcome for the calling hand; the text is returned unchanged."""
    tool_report.note(outcome=getattr(out, "outcome", default))
    return out


@frame_language.pinned
def inspect(task_id: str, action: str = "status", path: str = "", query: str = "",
            glob: str = "**/*", start: int = 1, end: int = 0,
            start_char: int = 0, expected_sha256: str = "", module: str = "", limit: int = 40, cursor: str = "") -> str:
    out = _inspect(task_id, action, path, query, glob, start, end, start_char, expected_sha256, module, limit, cursor)
    return out if isinstance(out, InspectReply) else InspectReply(out, "ok")


@frame_language.pinned
def _inspect(task_id: str, action: str = "status", path: str = "", query: str = "",
             glob: str = "**/*", start: int = 1, end: int = 0,
             start_char: int = 0, expected_sha256: str = "", module: str = "", limit: int = 40, cursor: str = "") -> str:
    # Рычаг наблюдения стоит ДО разбора задачи: перечислить и снять наблюдение она
    # вправе и тогда, когда задача, из чьей цели оно выросло, давно закрыта или
    # потеряна, — иначе «снять» работало бы ровно там, где оно уже не нужно.
    if str(action or "").strip().lower() in ("watch", "unwatch", "watching"):
        return InspectReply(upstream_lever(action, task_id=task_id, arg=query or path), "unknown")
    task, root, err = _task_root(task_id)
    action = str(action or "status").strip().lower()
    # Durable observations survive disposable worktrees; file and mutation
    # operations still require the ordinary root admission below.
    if err and (task is None or action not in {"status", "history",'coordination'}):
        return InspectReply(err, "refused")
    assert task is not None
    if action == "history":
        return json.dumps(_events(task_id, max(1, min(int(end or 30), 200))), ensure_ascii=False, indent=2)
    if action in {"definition", "callers", "callees"}:
        result = forge_intelligence.code_query(action, "task:" + task_id, path, query, module, limit, cursor, home=BASE)
        return InspectReply(json.dumps(result, ensure_ascii=False), "refused" if result.get("error") else "ok")
    remote = _remote_client(task) if root is not None else None
    if action == "orientation":
        return _orientation_text(task)
    if action == "coordination":
        return json.dumps(_coordinator_state(task), ensure_ascii=False, indent=2)
    if action == "source_revision":
        if task.get("scope") in {"host", "windows"} or task.get("self_review") or task.get("source_update"):
            return InspectReply("Selected context sources are for ordinary local Forge tasks.", "refused")
        assert root is not None
        try:
            metadata, _ = _worker_source(root, path)
        except (ValueError, OSError) as exc:
            return InspectReply(f"Source revision unavailable: {exc}", "refused")
        return json.dumps(metadata, ensure_ascii=False)
    if action == "status":
        # Join graph and worker observations under one lock. A status read
        # must not write back a graph or migrate a legacy plan.
        if err:
            agents = _worker_tree(task_id)
            jobs = _units(task_id, "processes")
            checks = _units(task_id, "verifications")
            swarm_plan = forge_swarm.load(_task_dir(task_id))
        else:
            with _mutation_lock(task_id):
                agents = _worker_tree(task_id)
                jobs = _units(task_id, "processes")
                checks = _units(task_id, "verifications")
                snapshots = {row["id"]: row for row in agents}
                swarm_plan = forge_swarm.refresh(
                    _task_dir(task_id), lambda aid: snapshots.get(aid, {"status": "lost"}), persist=False)
        git = _git_root(root) if root is not None and remote is None else None
        if err:
            git_block = frame_language.text('forge.io.33')
        elif remote is not None:
            with _remote_observations(task):
                git_block = remote.workspace_inspect(str(root), "status")
        else:
            git_block = ((_git_text(git, "status", "--short", "--branch") or frame_language.text('forge.io.34'))
                         if git else frame_language.text('forge.io.35'))
        return _cap("\n".join([
            f"{task_id} [{task.get('status')}] {task.get('goal')}",
            *_finish_status(task),
            frame_language.text('forge.io.53') + json.dumps(_coordinator_state(task), ensure_ascii=False),
            frame_language.text('forge.io.51', v1=f"{task.get('root')}", v3=f"{task.get('isolation')}"),
            *([frame_language.text('forge.io.36', v1=f'{err}')] if err else []),
            frame_language.text('forge.io.52', v1=f'{_unit_counts(agents)}', v3=f'{_unit_counts(jobs)}', v5=f'{_unit_counts(checks)}'),
            frame_language.text('forge.io.37', v1=f"{sum((r.get('status') in _LIVE_UNIT_STATES | {'unknown'} for r in agents))}", v3=f"{task.get('max_active_workers') or 'auto'}"),
            *(f"- {r['id']} [{r.get('status')}] parent={r.get('parent_unit_id') or '-'} "
              f"result_sha256={r.get('result_sha256') or '-'} "
              f"dispositions={','.join(d.get('disposition', '') for d in r.get('dispositions', [])) or '-'} "
              f"stop={str((r.get('stop_receipt') or {}).get('state') or '-')[:100]}"
              for r in agents[:100]),
            (forge_swarm.summary(swarm_plan) if swarm_plan else frame_language.text('forge.io.38')),
            ((frame_language.text('forge.io.54', v0=f"{task.get('scope')}")) if remote is not None else "git:\n") + git_block,
            frame_language.text('forge.io.39') + "\n".join(
                f"- {e.get('at')} {e.get('kind')}: {e.get('summary') or e.get('command') or e.get('path') or ''}"
                for e in _events(task_id, 12)
            ),
        ]) + _upstream_note(task))
    assert root is not None
    if action == "lessons":
        return forge_learning.format_recall(
            forge_learning.recall(STATE_DIR, query or str(task.get("goal") or ""), root,
                                  limit=end or 5)
        )
    if action == "observations" and task.get("scope") == "windows":
        return computer_memory.task_report(task_id, limit=end or 80)
    if action == "mailbox":
        return json.dumps(forge_swarm.mailbox(_task_dir(task_id), end or 100),
                          ensure_ascii=False, indent=2)
    if remote is not None:
        # Neither serverd brokerops.inspect nor the Windows fs.read adapter
        # supports the local revision/cursor protocol. Never silently downgrade
        # an exact continuation into an unguarded remote read.
        if start_char or expected_sha256:
            return InspectReply(frame_language.text('forge.io.40'),
                                "refused")
        with _remote_observations(task):
            # The remote backend answers in its own words; its success is not claimed here.
            return InspectReply(remote.workspace_inspect(
                str(root), action, path=path, query=query, glob=glob, start=start, end=end,
                base=str(task.get("base_commit") or ""),
            ), "unknown")
    if action == "diff":
        git = _git_root(root)
        if not git:
            return InspectReply(frame_language.text('forge.io.41'), "refused")
        base = task.get("base_commit") or "HEAD"
        status = _git_text(git, "status", "--short")
        diff = _git_text(git, "diff", "--stat", str(base)) + "\n" + _git_text(git, "diff", str(base))
        return _cap((status + "\n" + diff).strip() or frame_language.text('forge.io.42'), 30000)
    if action == "model":
        return json.dumps(forge_intelligence.project_model(root), ensure_ascii=False, indent=2)
    if action == "overview":
        return _cap(json.dumps(forge_intelligence.project_overview(root),
                               ensure_ascii=False, indent=2), 40000)
    if action == "review":
        return _cap(json.dumps(forge_intelligence.review_snapshot(
            root, str(task.get("base_commit") or "")), ensure_ascii=False, indent=2), 40000)
    if action == "symbols":
        return _cap(json.dumps(forge_intelligence.symbols(root, path=path, query=query),
                               ensure_ascii=False, indent=2), 30000)
    if action == "references":
        if not query:
            return InspectReply(frame_language.text('forge.io.43'), "refused")
        return _cap(json.dumps(forge_intelligence.references(root, query, path=path),
                               ensure_ascii=False, indent=2), 30000)
    if action == "diagnostics":
        changed = forge_intelligence.changed_files(root, str(task.get("base_commit") or ""))
        return _cap(json.dumps(forge_intelligence.diagnostics(root, path=path, changed=changed),
                               ensure_ascii=False, indent=2), 30000)
    if action == "impact":
        return _cap(json.dumps(forge_intelligence.impact(
            root, base=str(task.get("base_commit") or "")), ensure_ascii=False, indent=2), 30000)
    if action == "checks":
        return _cap(json.dumps(forge_intelligence.verification_plan(
            root, str(task.get("base_commit") or ""), full=False),
            ensure_ascii=False, indent=2), 30000)
    p, path_err = _inside(root, path)
    if path_err:
        return InspectReply(path_err, "refused")
    assert p is not None
    if action == "read":
        if not p.is_file():
            return InspectReply(frame_language.text('forge.io.44', v1=f'{p.relative_to(root)}'), "refused")
        raw = p.read_bytes()
        if b"\x00" in raw[:4096]:
            return frame_language.text('forge.io.45', v0=f'{p.relative_to(root)}', v2=f'{len(raw)}', v4=f'{hashlib.sha256(raw).hexdigest()[:16]}')
        if start_char or expected_sha256:
            return _read_page(p, root, raw, start=start, end=end,
                              start_char=start_char, expected_sha256=expected_sha256)
        lines = raw.decode("utf-8", "replace").splitlines()
        s = max(1, int(start or 1))
        e = min(len(lines), int(end or (s + 499)))
        body = "\n".join(f"{i:>5}\t{lines[i-1]}" for i in range(s, e + 1))
        tail = frame_language.text('forge.io.46', v1=f'{len(lines)}', v3=f'{e + 1}') if e < len(lines) else ""
        legacy = f"{p.relative_to(root)} · sha256={hashlib.sha256(raw).hexdigest()[:16]}\n{body}{tail}"
        if len(legacy) <= 8000:
            return legacy
        return _read_page(p, root, raw, start=start, end=end,
                          start_char=0, expected_sha256="")
    if action == "list":
        if not p.is_dir():
            return InspectReply(frame_language.text('forge.io.47', v1=f'{p.relative_to(root)}'), "refused")
        entries = []
        for child in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:400]:
            mark = "/" if child.is_dir() else f" · {child.stat().st_size}B"
            entries.append(child.name + mark)
        return "\n".join(entries) or frame_language.text('forge.io.48')
    if action == "search":
        if not query:
            return InspectReply(frame_language.text('forge.io.49'), "refused")
        import run_context
        import forge_search_step
        request = {'root':str(root), 'path':str(p), 'query':query,
                   'glob':glob, 'rg':shutil.which('rg'), 'skip_dirs':sorted(_SKIP_DIRS),
                   'labels': {key: frame_language.text('forge.search.' + key)
                              for key in ('missing', 'none', 'io', 'limit', 'matches', 'partial',
                                          'failure', 'regex', 'mask')}}
        if run_context.current_run() is not None and not os.environ.get('PRAXIS_TEST'):
            import search_execution
            # Root/task admission above remains in the parent. Only the heavy
            # read/regex/rg effect crosses the private serializable boundary.
            value = search_execution.call([sys.executable, '-I', '-S', '-B',
                str(Path(__file__).with_name('forge_search_step.py'))], request)
            if value is None:
                return InspectReply(frame_language.text('forge.io.50'), 'unknown')
        else:
            value = forge_search_step.execute(request)
        content = value['content']
        if value.get('cap'):content = _cap(content, value['cap'])
        return InspectReply(content, value['outcome'])
    return InspectReply("action: status | orientation | overview | review | model | symbols | references | "
                        "diagnostics | impact | checks | lessons | observations | mailbox | read | list | "
                        "search | diff | history", "refused")


class EditReply(str):
    """Current single-file/patch outcome, separate from any localized display caption."""
    def __new__(cls, text, status, **fields):
        if status not in {'confirmed', 'refused', 'in_doubt', 'ok'}:
            raise ValueError('invalid edit outcome')
        value = super().__new__(cls, text)
        value.edit_result = {'status': status, 'message': str(text),
                             'before_sha256': None, 'after_sha256': None, **fields}
        return value


@frame_language.pinned
def _edit_unlocked(task_id: str, action: str, path: str = "", content: str = "", old: str = "",
                   new: str = "", patch: str = "", expected_sha256: str = "", files=None, mode: str = "snapshot", _typed_result=False, all: bool=False) -> str:
    task, root, err = _task_root(task_id)
    if err:
        return err
    assert task is not None and root is not None
    remote = _remote_client(task)
    action = str(action or '').strip().lower()
    if action == 'batch' or files is not None:
        import edit_batch
        if action != 'batch' or path or content or old or new or patch or expected_sha256 or all:
            return edit_batch.render(edit_batch.refused(files, frame_language.text('forge.edit.0')))
        if remote is not None:
            return edit_batch.render(edit_batch.refused(files, frame_language.text('forge.edit.1')))
        value = edit_batch.apply(files, lambda name: _inside(root, name), mode)
        _event(task_id, 'batch_edit', outcome=value['status'], files=value['files'])
        return edit_batch.render(value)
    if not isinstance(all, bool) or (all and action!='replace'):
        return frame_language.text('forge.edit.2')
    if mode != 'snapshot':
        return frame_language.text('forge.edit.3')
    if remote is not None:
        if all and getattr(remote, 'NEGOTIATES_EDIT_ALL', False) is not True:
            return frame_language.text('forge.edit.4')
        with _remote_observations(task):
            if _typed_result:
                import editor
                try:
                    result = remote.workspace_edit_result(str(root), action, path=path, content=content,
                        old=old, new=new, patch=patch, expected_sha256=expected_sha256,
                        **({'all': True} if all else {}))
                except Exception as exc:
                    result = {'ok': False, 'code': 'unknown', 'error': frame_language.text('forge.edit.5', v1=f'{type(exc).__name__}')}
                return 'remote_edit: ' + json.dumps(editor.remote_result(result), ensure_ascii=False)
            return EditReply(remote.workspace_edit(
                str(root), action, path=path, content=content, old=old, new=new, patch=patch,
                expected_sha256=expected_sha256, **({'all': True} if all else {}),
            ), 'in_doubt')
    action = str(action or "").strip().lower()
    if action == "patch":
        if expected_sha256:
            return (frame_language.text('forge.edit.6'))
        patch = str(patch or content or "")
        if not patch.strip():
            return frame_language.text('forge.edit.7')
        try:
            check = _run(["git", "apply", "--check", "--whitespace=nowarn", "-"], cwd=root,
                         timeout=30, input_text=patch)
        except Exception as exc:
            return frame_language.text('forge.edit.8', v1=f'{type(exc).__name__}', v3=f'{exc}')
        if check.returncode != 0:
            return frame_language.text('forge.edit.9') + _cap((check.stderr or check.stdout).strip(), 5000)
        apply = _run(["git", "apply", "--whitespace=nowarn", "-"], cwd=root,
                     timeout=30, input_text=patch)
        if apply.returncode != 0:
            return EditReply(frame_language.text('forge.edit.10') + _cap((apply.stderr or apply.stdout).strip(), 5000), 'in_doubt')
        changed = _git_text(_git_root(root) or root, "status", "--short")
        _event(task_id, "patch_applied", summary=f"{len(patch)} chars", changed=changed[:1000])
        return EditReply(frame_language.text('forge.edit.11') + (changed or frame_language.text('forge.edit.12')), 'ok')

    p, path_err = _inside(root, path)
    if path_err:
        return path_err
    assert p is not None
    rel = str(p.relative_to(root))
    try:
        raw, digest = hands.snapshot(p)
    except OSError as exc:
        return frame_language.text('forge.edit.13', v1=f'{rel}', v3=f'{type(exc).__name__}')
    conflict = hands.version_conflict(expected_sha256, digest)
    if conflict:
        return conflict
    before = (digest or "")[:16]
    if action == "write":
        try:
            data = str(content or "").encode("utf-8")
        except UnicodeError:
            return frame_language.text('forge.edit.14')
    elif action == "replace":
        if raw is None:
            return frame_language.text('forge.edit.15', v1=f'{rel}')
        data, refusal = hands.replace_once(raw, old, new, all=all)
        if data is None:
            return refusal
    else:
        return "action: write | replace | patch"
    result = hands.publish(p, data, digest,
                           recheck=lambda: "" if _inside(root, path)[0] == p else frame_language.text('forge.edit.16'))
    if result["status"] != "confirmed":
        return EditReply(result["message"], result["status"],
                         before_sha256=result["before_sha256"], after_sha256=result["after_sha256"])
    after = result["after_sha256"]
    _event(task_id, f"file_{action}", path=rel, before=before, after=after[:16],
           summary=f"{rel} {before or 'new'}->{after[:16]}")
    replacements = (raw.decode('utf-8').count(old) if all else 1) if action == "replace" else None
    counts = f"; replacements={replacements}" if replacements is not None else ""
    return EditReply(frame_language.text('forge.edit.17', v0=f'{action}', v2=f'{rel}', v4=f"{before or 'new'}", v6=f'{after}', v8=f'{len(data)}', v10=f'{counts}'), 'confirmed', before_sha256=result['before_sha256'], after_sha256=after, **({'replacements': replacements} if replacements is not None else {}))


def _edit_outcome(reply: str) -> str:
    """Read current producer metadata, with read-only support for legacy replies."""
    if isinstance(reply, EditReply):
        return reply.edit_result['status']
    # Read-only legacy compatibility. Current translated producers carry metadata.
    text = str(reply or "")
    if text.startswith('remote_edit: '):
        try:return json.loads(text[13:])['status']
        except (ValueError,KeyError):return 'in_doubt'
    if text.startswith('batch: '):
        try:
            return json.loads(text[7:])['status']
        except (ValueError, KeyError):
            return 'in_doubt'
    if text.startswith(("Исход правки неизвестен", "Исход неизвестен", "Patch прошёл check")):
        return "in_doubt"
    if re.match(r"(write|replace): .+; sha256 ", text):
        return "confirmed"
    if text.startswith("Patch применён"):
        return "ok"
    return "refused"


@frame_language.pinned
def edit(task_id: str, action: str, path: str = "", content: str = "", old: str = "",
         new: str = "", patch: str = "", expected_sha256: str = "",
         _parent_request_path: str = "", files=None, mode: str = "snapshot", _script_context=None, _typed_result=False, all: bool=False) -> str:
    if not isinstance(all, bool):
        tool_report.note(outcome='refused', target=str(path))
        return frame_language.text('forge.edit.18')
    out = _edit_guarded(task_id, action, path=path, content=content, old=old, new=new, patch=patch,
                        expected_sha256=expected_sha256, _parent_request_path=_parent_request_path, files=files, mode=mode, _script_context=_script_context, _typed_result=_typed_result, all=all)
    if (str(action or '').strip().lower() == 'batch' or files is not None) and not out.startswith('batch: '):
        import edit_batch
        out = edit_batch.render(edit_batch.refused(files, out))
    tool_report.note(outcome=_edit_outcome(out), target=str(path or (", ".join(str(f.get("path", "")) for f in files if isinstance(f, dict)) if isinstance(files, list) else "(patch)")))
    return out


@frame_language.pinned
def _edit_guarded(task_id: str, action: str, path: str = "", content: str = "", old: str = "",
                  new: str = "", patch: str = "", expected_sha256: str = "",
                  _parent_request_path: str = "", files=None, mode: str = "snapshot", _script_context=None, _typed_result=False, all: bool=False) -> str:
    _, _, root_error = _task_root(task_id)
    if root_error:
        return root_error
    result: str | None = None
    try:
        with _mutation_lock(task_id) as beat:
            command_unit = ''
            if _script_context is not None:
                import forge_script
                try:
                    _parent_request_path, command_unit = forge_script.validate(sys.modules[__name__],task_id,_script_context)
                except (ValueError, OSError, TypeError) as exc:
                    return frame_language.text('forge.edit.19', v1=f'{exc}')
            reason = (_admission_reason(task_id, _parent_request_path, general=True, executing_process=command_unit)
                      if command_unit else _admission_reason(task_id, _parent_request_path, general=True))
            if reason:
                return frame_language.text('forge.edit.20', v1=f'{reason}')
            # Правка — один вызов, ударить внутри него нечем; объявляем срок молчания
            # заранее, иначе порог бездействия снесёт замок из-под работающей руки.
            beat(_remote_step_lease(get(task_id)))
            task, root, err = _task_root(task_id)
            if not err and task is not None and root is not None and _remote_client(task) is None \
                    and str(action or "").strip().lower() in {"write", "replace", "patch", "batch"}:
                # Task mutexes differ across coding tasks. A multi-file patch
                # and fs_edit share the workshop's short mutation transaction,
                # including both git apply --check and git apply itself.
                import workshop
                with workshop.mutation_lock() as lock:
                    result = _edit_unlocked(task_id, action, path=path, content=content,
                                            old=old, new=new, patch=patch,
                                            expected_sha256=expected_sha256, files=files, mode=mode,
                                            **({"_typed_result": True} if _typed_result else {}), **({"all": True} if all else {}))
                if lock.lost_to_takeover:
                    if result.startswith('batch: '):
                        import edit_batch
                        return edit_batch.render(edit_batch.uncertain(json.loads(result[7:]), frame_language.text('forge.edit.21')))
                    return EditReply(frame_language.text('forge.edit.22'), 'in_doubt')
                return result
            result = _edit_unlocked(task_id, action, path=path, content=content, old=old, new=new,
                                    patch=patch, expected_sha256=expected_sha256, files=files, mode=mode,
                                            **({"_typed_result": True} if _typed_result else {}), **({"all": True} if all else {}))
            return result
    except OSError as exc:  # TimeoutError — его подкласс
        if result is not None:
            if result.startswith('batch: '):
                import edit_batch
                return edit_batch.render(edit_batch.uncertain(json.loads(result[7:]), frame_language.text('forge.edit.23', v1=f'{type(exc).__name__}')))
            log.warning("task %s: замок не отпустился после правки", task_id, exc_info=True)
            return EditReply(frame_language.text('forge.edit.24', v1=f'{type(exc).__name__}', v3=f'{result}'), 'in_doubt')
        if isinstance(exc, TimeoutError):
            return frame_language.text('forge.edit.25', v1=f'{exc}')
        raise


# Потолок руки в agent.py (TOOL_CEILING_SEC). Импортировать нельзя — agent сам импортирует
# forge; держим числом и держим В КУРСЕ ЕЁ (см. _remote_run_deadline).
_HAND_CEILING_SEC = _env_sec("PRAXIS_TOOL_CEILING_SEC", 600.0)
# Срок синхронной УДАЛЁННОЙ команды, когда достижимого срока не назвали. Строго ниже
# потолка руки: выше него ответа не дождётся никто — ход срубается раньше.
REMOTE_RUN_DEADLINE_SEC = _env_sec("PRAXIS_FORGE_REMOTE_RUN_SEC", 540.0)


@frame_language.pinned
def _remote_run_deadline(asked: int) -> tuple[int, str]:
    """Сколько секунд реально дадим удалённой команде + приписка ей. -> (срок, текст).

    ⚠ Контракт врал ровно в двух случаях. coding_run(timeout=0) обещан «без предела», а
    на host уходил в serverd_client с фактическим часом (и двумя при ретрае) — при
    потолке руки 600с. И любой срок ВЫШЕ потолка — то же самое: демон досчитает, а ход
    уже срублен, ответ пропадёт молча. Предел был, просто неназванный.
    Достижимый срок, который она назвала сама, не трогаем: это её выбор, а не наш.

    ⚠ 27.07. Ноль в PRAXIS_TOOL_CEILING_SEC — штатный способ СНЯТЬ потолок руки
    (`agent.py: if TOOL_CEILING_SEC <= 0`), и serverd_client печатает ей ровно это.
    Пока _env_sec поднимал ноль до единицы, снятый потолок читался здесь как «потолок
    в одну секунду»: её срок молча переписывался, а приписка объясняла это пределом,
    которого нет. Нет потолка — нечем и незачем резать; свой предел на этом пути
    назовёт serverd_client в собственном ответе."""
    ceiling = int(_HAND_CEILING_SEC)
    limit = int(REMOTE_RUN_DEADLINE_SEC)
    if ceiling <= 0 or limit <= 0:
        return asked, ""
    if asked and asked <= ceiling:
        return asked, ""
    wanted = frame_language.text('forge.execution.0') if not asked else frame_language.text('forge.execution.1', v0=f'{asked}')
    # ⚠ 27.07. Здесь стояло «срок этой удалённой команде — {limit}с», и это было неправдой
    # на один шаг: клиент (`serverd_client._run_budget`) режет бюджет ещё раз под свой
    # длинный ярус (540 просим → 480 достаётся команде) и сам называет ей это строкой
    # «[срок] демону передан бюджет …». Своё число называем как своё: сколько прошу.
    return limit, (frame_language.text('forge.execution.2', v1=f'{limit}', v3=f'{wanted}', v5=f'{int(_HAND_CEILING_SEC)}'))


@frame_language.pinned
def _stop_foreground(proc: subprocess.Popen) -> tuple[bool, str]:
    """Stop a timed-out local command while its unreaped PID still pins the group.

    subprocess.run(..., timeout=...) kills only its shell leader.  A child in
    the same session may outlive it; don't turn that into a terminal receipt.
    """
    from command_process import CommandProcess
    if isinstance(proc, CommandProcess):
        return proc.stop_tree()
    if os.name == "nt":
        # The Popen handle is the only identity we retain on Windows. If the
        # shell already exited, its PID is not authority to taskkill a tree:
        # its descendants might remain and the number may have been recycled.
        if proc.poll() is not None:
            return False, frame_language.text('forge.execution.3')
        try:
            killed = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                    capture_output=True, timeout=15)
            if killed.returncode != 0:
                return False, frame_language.text('forge.execution.4', v1=f'{killed.returncode}')
            proc.wait(timeout=2)
            return True, frame_language.text('forge.execution.5')
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, frame_language.text('forge.execution.6', v0=f'{type(exc).__name__}')
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if sig == signal.SIGKILL:
                # The unreaped leader still pins its PID, but a census that
                # never read the group cannot justify escalating this stop.
                before = _group_live_members(proc.pid)
                if before is False:
                    proc.wait(timeout=2)
                    return True, frame_language.text('forge.execution.7')
                if before is None:
                    return False, frame_language.text('forge.execution.8')
                os.killpg(proc.pid, sig)
            end = time.monotonic() + 1.0
            while time.monotonic() < end:
                live = _group_live_members(proc.pid)
                if live is False:
                    proc.wait(timeout=2)
                    return True, frame_language.text('forge.execution.9')
                # A transient unreadable /proc row is not an exit witness,
                # but neither should ONE busy census strand a still-running
                # descendant before the already-bounded stop window expires.
                time.sleep(.05)
            after = _group_live_members(proc.pid)
            if after is False:
                proc.wait(timeout=2)
                return True, frame_language.text('forge.execution.10')
            if after is None:
                return False, frame_language.text('forge.execution.11')
        return False, frame_language.text('forge.execution.12')
    except ProcessLookupError:
        # A missing leader is not a missing group.  Only the group census can
        # establish that its foreground descendants also left.
        if _group_live_members(proc.pid) is False:
            proc.wait(timeout=2)
            return True, frame_language.text('forge.execution.13')
        return False, frame_language.text('forge.execution.14')
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, frame_language.text('forge.execution.15', v0=f'{type(exc).__name__}')


def _retain_foreground_unknown(task_id: str, proc: subprocess.Popen, command: str,
                               place: Path, log_path: Path, reason: str, born: str,
                               unit_id: str, parent_unit_id: str) -> str:
    """Unproven timeout remains a task-scoped process unit for poll/Stop/finish."""
    d = _unit_dir(task_id, "processes", unit_id)
    with _mutation_lock(task_id):
        # The admission record owns this command even when its outcome becomes
        # uncertain. A second identity would orphan the first and lose ancestry.
        if not (d / 'request.json').exists():
            _atomic_json(d / 'request.json', {
                'id': unit_id, 'task_id': task_id, 'command': command, 'cwd': str(place),
                'supervisor_pid': proc.pid, 'supervisor_started_at': born,
                'parent_unit_id': parent_unit_id, 'log': str(log_path),
                'status': 'running', 'created': _now(),
            })
        # A concurrent Stop may already have proved the exit. Do not downgrade
        # that exact receipt with our older failed census.
        settled = _read_json(d / 'stop.json', {}) or {}
        import forge_recovery
        if forge_recovery.read_recovery(d):
            return unit_id
        if settled.get('state') == 'settled' and (d / 'result.json').exists():
            return unit_id
        _atomic_json(d / "state.json", {"child_pid": proc.pid, "foreground": True,
                                         "child_started_at": born, "command": command})
        _atomic_json(d / "stop.json", {"state": "unresolved", "requested": _now(),
                                        "note": reason})
    _RUNNERS[proc.pid] = proc
    _event(task_id, "command_timeout_unconfirmed", process_id=unit_id,
           summary=f"{unit_id}: {reason}; log {log_path}")
    return unit_id


def _note_remote_run(command: str, cwd: str, reply: str) -> None:
    """Удалённая команда отвечает JSON: журналу нужны её исход и код выхода."""
    try:
        row = json.loads(reply)
    except ValueError:
        tool_report.note(outcome="refused", target=str(cwd))
        return
    if not isinstance(row, dict):
        return
    result = row.get("remote_result") if isinstance(row.get("remote_result"), dict) else {}
    code, status, place = result.get("exit", result.get("exit_code")), str(row.get("status")), str(row.get("cwd") or "")
    location = {"cwd": place} if place else {"requested_cwd": str(cwd)}
    tool_report.execution({"kind": "remote", "command": command, **location, "cwd_space": "remote", "status": status, "exit_code": code,
                           "operation_id": row.get("remote_id") or row.get("id")})
    tool_report.note(outcome="in_doubt" if status == "unknown" else
                     "ok" if status == "done" and code in (0, None) else "failed", target=place)


# Одна оболочка: обычный shell и Forge оба запускают bash, /bin/sh понимает меньше.
_FORGE_SHELL = (shutil.which("bash") if os.name != "nt" else None)


@frame_language.pinned
def run_python(task_id: str, code: str, cwd: str = ".", timeout: int = 600,
               _parent_request_path: str = "") -> str:
    """Direct Python argv, within the same task custody and Stop protocol as run."""
    if not isinstance(code, str):
        tool_report.note(outcome="refused")
        return frame_language.text('forge.execution.17')
    return run(task_id, "<python>", cwd, timeout, _parent_request_path,
               _python_code=code)


@frame_language.pinned
def run_command(task_id: str, argv: list, cwd: str = ".", timeout: int = 0,
                stdin_text: str | None = None, _parent_request_path: str = "",
                env: dict | None = None, outputs: list | None = None,
                scratch: list | None = None) -> str:
    """One program with exact argv in this task: run's admission, custody, log and Stop."""
    import command_execution
    try:
        argv = command_execution.validate_argv(argv)
        if stdin_text is not None and not isinstance(stdin_text, str):
            raise command_execution.ArgvRefusal(frame_language.text('forge.execution.18'))
        env = command_execution.validate_env(env)
        for label, value in (("outputs", outputs), ("scratch", scratch)):
            command_execution.declared_paths(value, ".", label=label)
    except command_execution.ArgvRefusal as exc:
        tool_report.note(outcome="refused")
        return frame_language.text('forge.execution.19', v1=f'{exc}')
    return run(task_id, shlex.join(argv), cwd, timeout, _parent_request_path,
               _argv=argv, _stdin_text=stdin_text, _env=env, _outputs=outputs, _scratch=scratch)


@frame_language.pinned
def run(task_id: str, command: str, cwd: str = ".", timeout: int = 600,
        _parent_request_path: str = "", *, _python_code: str | None = None,
        _argv: list[str] | None = None, _stdin_text: str | None = None,
        _env: dict | None = None, _outputs: list | None = None,
        _scratch: list | None = None) -> str:
    """`command` is a shell string, except with _argv/_python_code where it is a label only."""
    task, root, err = _task_root(task_id)
    if err:
        return err
    assert task is not None and root is not None
    remote = _remote_client(task)
    if remote is not None:
        if _python_code is not None:
            tool_report.note(outcome="refused", target=str(root))
            return frame_language.text('forge.execution.20')
        if _argv is not None:
            # Host serverd starts `/bin/sh -c command` and the Windows task route is
            # PowerShell: neither has a typed argv request yet. Never fall back to a string.
            tool_report.note(outcome="refused", target=str(root))
            return (frame_language.text('forge.execution.21', v1=f"{task.get('scope') or 'remote'}"))
        # ⚠ Тот же рельс, что и на shell: задача со scope=host отдаёт произвольную
        # команду root-брокеру, и адверсарка 26.07 прошла ею мимо рельса хардбота
        # («rm -rf /opt/hardbot2/data && docker restart hardbot2-bot-1» → root, ok).
        # Субагент — это её рука, а не отдельное существо с другими правами.
        try:
            import stewardship
            denied = stewardship.check(command=command)
            if denied:
                return denied
        except Exception:
            log.debug("рельс хардбота не отработал на forge.run", exc_info=True)
        asked = max(0, int(timeout or 0))
        given, deadline_note = _remote_run_deadline(asked)
        import forge_remote_run
        out = forge_remote_run.run(sys.modules[__name__], task_id, command, cwd, given, _parent_request_path)
        _note_remote_run(command, cwd, out)
        return out + deadline_note
    place, path_err = _inside(root, cwd)
    import command_execution
    program = None
    output_paths, scratch_paths = [], []
    if _argv is not None:
        reason = path_err or ("" if place is not None and place.is_dir() else frame_language.text('forge.execution.22', v1=f'{cwd}'))
        if not reason:
            program = command_execution.resolve_program(
                _argv[0], place, command_execution.child_env(None, _env or {}))
            if program is None:
                reason = (frame_language.text('forge.execution.23', v1=f'{_argv[0]!r}'))
        if not reason:
            try:
                output_paths = command_execution.declared_paths(_outputs, place, label="outputs")
                scratch_paths = command_execution.declared_paths(_scratch, place, label="scratch")
                command_execution.check_scratch(scratch_paths, place)
                for declared in output_paths:
                    _, outside = _inside(root, str(declared))
                    if outside:
                        raise command_execution.ArgvRefusal(frame_language.text('forge.execution.24', v1=f'{declared}'))
            except command_execution.ArgvRefusal as exc:
                reason = str(exc)
        if reason:
            tool_report.note(outcome="refused", target=str(place or root))
            return frame_language.text('forge.execution.25') + reason + command_execution.argv_facts(
                executor=f"forge task {task_id}", cwd=place or cwd, argv=_argv, program=None,
                stdin_text=_stdin_text, started=False)
    if path_err or place is None or not place.is_dir():
        return path_err or frame_language.text('forge.execution.27', v1=f'{cwd}')
    command = str(command or "").strip()
    if not command:
        return frame_language.text('forge.execution.28')
    seconds = max(0, int(timeout or 0))
    stop_fact = None
    outputs_before = [command_execution.path_state(p) for p in output_paths]
    t0 = time.monotonic()
    log_path = _task_dir(task_id) / "runs" / f"{_dt.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc = None
    born = ""
    unresolved = ""
    unit_id = _id("proc")
    directory = _unit_dir(task_id, "processes", unit_id)
    import command_execution
    before_workspace = None
    try:
        with log_path.open("wb") as log_file, ExitStack() as inputs:
            with _mutation_lock(task_id):
                reason = _admission_reason(task_id, _parent_request_path, general=True)
                if reason:
                    if _argv is not None:
                        tool_report.note(outcome="refused", target=str(place))
                    return frame_language.text('forge.execution.29', v1=f'{reason}')
                before_workspace = command_execution.workspace_snapshot(place)
                parent_id, _ = _worker_parent(task_id, _parent_request_path)
                import forge_script
                script_env, script_binding = forge_script.issue(task_id,unit_id,_parent_request_path,base=BASE)
                typed = ({"argv": list(_argv), "env_names": sorted(_env or ()),
                          "outputs": [str(p) for p in output_paths],
                          "scratch": [str(p) for p in scratch_paths]} if _argv is not None else {})
                intent={"id":unit_id,"task_id":task_id,"command_custody":"foreground-group-v1",
                    "script_edit_context":script_binding,
                    "command":command,**typed,"cwd":str(place),"cwd_space":"local","created":_now(),"status":"starting",
                    "parent_unit_id":parent_id,"log":str(log_path)}
                _atomic_json(directory/'request.json',intent)
                if _argv is not None:
                    launch, use_shell, executable = list(_argv), False, None
                    source = (inputs.enter_context(command_execution.text_input(_stdin_text))
                              if _stdin_text is not None else subprocess.DEVNULL)
                elif _python_code is None:
                    launch, use_shell, executable, source = command, True, _FORGE_SHELL, subprocess.DEVNULL
                else:
                    import python_execution
                    launch, use_shell, executable = python_execution.argv(), False, None
                    source = inputs.enter_context(python_execution.source_input(_python_code))
                proc = command_execution.launch(launch, shell=use_shell, executable=executable, stdin=source,
                                        cwd=str(place), stdout=log_file,defer_start=True,
                                        custody_directory=directory/'command-custody',
                                        **({'windows_job_name': _windows_job_name()} if os.name == 'nt' else {}),
                                        env=command_execution.child_env(script_env, _env) if _env else script_env)
                born = _proc_started_at(proc.pid)
                _RUNNERS[int(proc.pid)] = proc
                _atomic_json(directory / "request.json", {"id": unit_id, "task_id": task_id,
                    "command_custody": "foreground-group-v1", "script_edit_context":script_binding,
                    "command": command, **typed, "cwd": str(place), "cwd_space": "local", "created": intent['created'], "status": "running",
                    "supervisor_pid": proc.pid, "supervisor_started_at": born,
                    "parent_unit_id": parent_id, "log": str(log_path),
                    "command_identity": proc.custody_identity()})
                _atomic_json(directory / "state.json", {"foreground": True,
                    "child_pid": proc.pid, "child_started_at": born})
                if os.name == 'nt':
                    try:
                        import forge_windows_custody
                        forge_windows_custody.bind(sys.modules[__name__], directory, proc)
                    except BaseException:
                        proc.stop_tree()
                        raise
                proc.admit()
            deadline = time.monotonic() + seconds if seconds else None
            while True:
                denied = (_parent_request_path and not worker_control(_parent_request_path).get('allowed'))
                if (directory / 'stop-request.json').exists() or denied:
                    stopped, detail = _stop_foreground(proc)
                    if not stopped:
                        raise RuntimeError(frame_language.text('forge.execution.30') + detail)
                    break
                remaining = deadline - time.monotonic() if deadline is not None else None
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(command, seconds)
                try:
                    proc.wait(timeout=min(.1, remaining) if remaining is not None else .1)
                    break
                except subprocess.TimeoutExpired:
                    continue
        code, status = proc.returncode, "ok" if proc.returncode == 0 else "failed"
        if getattr(proc, '_stopped', False):status = 'stopped'
    except subprocess.TimeoutExpired:
        assert proc is not None
        stopped, detail = _stop_foreground(proc)
        stop_fact = {"confirmed": bool(stopped), "detail": str(detail)}
        code, status = -1, "timed_out" if stopped else "unknown"
        if not stopped:
            unresolved = _retain_foreground_unknown(task_id, proc, command, place,
                                                    log_path, detail, born, unit_id, parent_id)
    except Exception as exc:
        code, status = -1, "unknown" if proc is not None else "error"
        if proc is not None:
            unresolved = _retain_foreground_unknown(task_id, proc, command, place,
                                                    log_path, f"{type(exc).__name__}: {exc}", born, unit_id, parent_id)
        else:
            log_path.write_text(f"{type(exc).__name__}: {exc}", encoding="utf-8")
            if (directory / "request.json").exists():
                _atomic_json(directory / "result.json", {"status": "error", "finished": _now(),
                    "error": f"{type(exc).__name__}: {exc}",
                    "note": frame_language.text('forge.execution.31')})
    duration = round(time.monotonic() - t0, 3)
    if proc is not None and status != "unknown":
        with _mutation_lock(task_id):
            import forge_recovery
            if not (directory / "result.json").exists() and not forge_recovery.read_recovery(directory):
                _atomic_json(directory / "result.json", {"status": "done" if status == "ok" else status,
                    "code": code, "finished": _now(), "log": str(log_path), "duration_s": duration})
    out = log_path.read_text(encoding="utf-8", errors="replace")
    _event(task_id, "command", command=command, cwd=str(place), cwd_space="local", code=code, status=status,
           duration_s=duration, log=str(log_path), summary=f"{status} exit={code} {duration}s")
    note = frame_language.text('forge.execution.33', v1=f'{unresolved}') if unresolved else ""
    typed_receipt = {"argv": list(_argv), "program": program} if _argv is not None else {}
    tool_report.execution({"kind": "process", "command": command, **typed_receipt, "cwd": str(place), "cwd_space": "local",
                           "status": status, "exit_code": code, "duration_s": duration, "log": str(log_path)})
    outcome = {"ok": "ok", "unknown": "in_doubt"}.get(status, "failed")
    if _argv is not None and proc is None:
        outcome = "refused"  # nothing was spawned: a known non-effect for one exact program
    tool_report.note(outcome=outcome, target=str(place))
    # Scratch goes only when the tree is known gone (an unknown outcome may still be writing).
    scratch_rows = (command_execution.remove_scratch(scratch_paths, settled=status != "unknown",
                                                     launched=proc is not None)
                    if scratch_paths else None)
    changes = command_execution.workspace_changes(before_workspace, place, exclude=scratch_paths)
    if _argv is not None:
        observed = proc is not None and status not in {"timed_out", "unknown"}
        shown = code if observed else ("not started" if proc is None else "unobserved")
        return (_cap(str(out).strip() or frame_language.text('forge.execution.110')) + command_execution.argv_facts(
            executor=f"forge task {task_id}", cwd=place, argv=list(_argv), program=program,
            stdin_text=_stdin_text,
            # An exception after the custodian existed (e.g. at admission) leaves the start unknown.
            started=None if status == "unknown" and stop_fact is None else proc is not None,
            code=code if observed else None,
            timed_out=status == "timed_out" or stop_fact is not None, stop=stop_fact,
            env_names=tuple(_env or ()),
            outputs=(command_execution.output_facts(output_paths, outputs_before)
                     if output_paths else None),
            scratch=scratch_rows)
            + command_execution.tail(shown, status, changes, duration=duration, log=log_path,
                                     unresolved=unresolved))
    return _cap(str(out).strip() or frame_language.text('forge.execution.35')) + command_execution.tail(
        code, status, changes, duration=duration, log=log_path, unresolved=unresolved)


class CheckpointReply(str):
    """Local checkpoint evidence; display text remains a compatible str.

    Only the current producer can confirm committed or unchanged. A backend's
    unstructured text and a failed Git command cannot authorize integration.
    """
    def __new__(cls, text, *, status, sha=""):
        if status not in {"committed", "unchanged", "refused", "unknown"}:
            raise ValueError("invalid checkpoint status")
        value = super().__new__(cls, text)
        value.checkpoint_status = status
        value.sha = sha
        return value


@frame_language.pinned
def _checkpoint_unlocked(task_id: str, message: str = "forge checkpoint", *, _run_git=None) -> str:
    task, root, err = _task_root(task_id)
    if err:
        return CheckpointReply(err, status="refused")
    assert task is not None and root is not None
    remote = _remote_client(task)
    if remote is not None:
        with _remote_observations(task):
            out = remote.checkpoint(str(root), message)
        _event(task_id, "checkpoint", backend=remote.PROTOCOL,
               summary=f"{task.get('scope')}: {out[:300]}")
        return out
    git = _git_root(root)
    if not git:
        return CheckpointReply(frame_language.text('forge.execution.37'), status='refused')
    state, sha, text = forge_finish.checkpoint(_run_git or _run, git, message)
    if state == 'created':
        _event(task_id, 'checkpoint', summary=text, sha=sha)
    return CheckpointReply(text, status={'created': 'committed', 'unchanged': 'unchanged',
                                        'failed': 'unknown'}[state], sha=sha)


@frame_language.pinned
def checkpoint(task_id: str, message: str = "forge checkpoint", _parent_request_path: str = "") -> str:
    try:
        with _mutation_lock(task_id) as beat:
            reason = _admission_reason(task_id, _parent_request_path, general=True)
            if reason:
                return frame_language.text('forge.execution.43', v1=f'{reason}')
            # `add -A` + `commit` (или один удалённый checkpoint) идут секунды-десятки
            # секунд без единого удара — объявляем это, а не молчим (см. _remote_step_lease).
            beat(_remote_step_lease(get(task_id)))
            return _checkpoint_unlocked(task_id, message)
    except TimeoutError as exc:
        return frame_language.text('forge.execution.44', v1=f'{exc}')


def _unit_dir(task_id: str, kind: str, unit_id: str) -> Path:
    return _task_dir(task_id) / kind / unit_id


_LIVE_UNIT_STATES = {"starting", "running", "finishing", "waiting"}
_TERMINAL_AGENT_STATES = frozenset({"done", "error", "failed", "stalled", "stopped", "timed_out"})
# Докуда верить голому номеру процесса у ЛЕГАСИ-юнита (метку рождения пишем с 27.07).
# 0 = проверка выключена: номеру верим как раньше, без деградации в «unknown».
UNIT_LIVENESS_TRUST_SEC = _env_sec("PRAXIS_FORGE_UNIT_TRUST_H", 24.0, scale=3600.0)


def _pid_alive(pid: int, started_at: str = "") -> bool:
    if not pid:
        return False
    local = _RUNNERS.get(int(pid))
    if local is not None:
        if local.poll() is None:
            return True
        _RUNNERS.pop(int(pid), None)
        return False
    # started_at пуст → поведение прежнее (судим по номеру): _owner_alive не смеет
    # объявлять мёртвым того, о ком нечем судить.
    return _owner_alive(int(pid), str(started_at or ""))


@frame_language.pinned
def _unit_state(path: Path) -> dict:
    request = _read_json(path / "request.json", {}) or {}
    request.pop('custody_recovered', None)
    result = _read_json(path / "result.json")
    if isinstance(result, dict):
        result.pop('custody_recovered', None)
    import forge_recovery
    recovery = forge_recovery.read_recovery(path)
    if recovery:
        outcome = result if isinstance(result, dict) else {}
        status = str(outcome.get('status') or 'lost')
        if status not in forge_recovery.TERMINAL:
            status = 'lost'
        return {**request, **outcome, 'id': request.get('id') or path.name,
                'status': status, 'custody_recovered': True, 'liveness': recovery['outcome']}
    stop = _read_json(path / "stop.json")
    if isinstance(stop, dict) and stop.get("state") in {"pending", "unresolved"}:
        # A process-stop attempt may have signalled a child without proving the
        # whole tree exited. A racing supervisor result cannot discharge that
        # uncertainty; this unit must be reconciled before finish.
        return {**request, "id": request.get("id") or path.name,
                "status": "unknown", "liveness": str(stop.get("note") or frame_language.text('forge.workers.0'))}
    if (path / "stop-request.json").is_file() and not isinstance(result, dict):
        # A verify supervisor is still reconciling its private child groups;
        # the request is durable but not a terminal receipt. If the supervisor
        # dies before answering, the unknown remains visible to finish.
        return {**request, "id": request.get("id") or path.name,
                "status": "unknown", "liveness": frame_language.text('forge.workers.1')}
    if isinstance(result, dict):
        if path.parent.name == 'processes' and request.get('remote'):
            import forge_remote_run
            scope = (get(path.parents[1].name) or {}).get('scope') or 'self'
            projected = forge_remote_run.project_result(path, request, result, scope=scope)
            return {**request, **projected, 'id': request.get('id') or path.name}
        pid = int(request.get("supervisor_pid") or 0)
        local = _RUNNERS.get(pid)
        if local is not None:
            try:
                local.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                pass
            if local.poll() is not None:
                _RUNNERS.pop(pid, None)
        if path.parent.name == 'verifications':
            import forge_verify_remote
            owner = get(path.parents[1].name) or {}
            result['status'] = forge_verify_remote.result_status(request, result, scope=owner.get('scope') or 'self') or 'unknown'
        return {**request, **result, "id": request.get("id") or path.name}
    if request.get("remote"):
        remote_state = _read_json(path / "state.json", {}) or {}
        remote_state.pop('custody_recovered', None)
        return {**request, **remote_state,
                "status": "unknown", "liveness": frame_language.text('forge.workers.2')}
    if request.get("status") == "queued":
        return {**request, "id": request.get("id") or path.name}
    if path.parent.name == 'agents' and _unpublished_agent(path, request):
        # tick_queued still owns this admission. Lack of a PID before publication
        # is not an extinct attempt that finish may leave behind.
        return {**request, 'id': path.name, 'status': 'starting', 'liveness': 'publication pending'}
    if path.parent.name == "agents" and (bound := _bound_child_wait(path, request)):
        handoff = bound[0]
        if handoff.get("restart_requested"):
            refused = _read_json(path / "wait-restart-refused.json", {}) or {}
            if isinstance(refused, dict) and refused.get("wait_launch_id") == handoff.get("wait_launch_id"):
                return {**request, "id": path.name, "status": "unknown",
                        "liveness": "wait restart refused: " + str(refused.get("reason"))}
            pid = int(request.get("supervisor_pid") or 0)
            born = request.get("supervisor_started_at") or ""
            rebound = request.get("wait_launch_id") == handoff.get("wait_launch_id")
            if rebound and pid and born and _pid_alive(pid, born):
                return {**request, "id": path.name, "status": "starting"}
            return {**request, "id": path.name, "status": "unknown",
                    "liveness": "wait restart was claimed; launch or acceptance is unconfirmed"}
        return {**request, "id": path.name, "status": "waiting",
                "liveness": "durable child wait; physical process status is separate"}
    pid = int(request.get("supervisor_pid") or 0)
    born = str(request.get("supervisor_started_at") or "")
    state = {**request, "id": request.get("id") or path.name}
    if request.get("command_custody") == "foreground-group-v1" and not _pid_alive(pid, born):
        # This PID belongs to the shell, not to a durable group supervisor.
        # Losing it does not prove that its descendants stopped writing.
        # Only an explicit reconciliation/terminal receipt may release custody.
        state.update(status="unknown", liveness=frame_language.text('forge.workers.3'))
        return state
    if born or not pid:
        # ⚠ Та же болезнь, что чинил fb09430b в замке, но здесь она страшнее. В
        # контейнере номера маленькие: на проде четыре юнита висели `running` без
        # result.json с номерами 29409/71/72/111, и первый же спавн получал такой
        # номер. Значит finish НАВСЕГДА отвечал «Задача ещё живая: agents running=1»
        # — задачу нельзя было закрыть никогда, а state_line постоянно врал.
        # Метка рождения делает ответ доказуемым.
        state["status"] = "running" if _pid_alive(pid, born) else "lost"
        return state
    created = _wake_parse_iso(str(request.get("created") or ""))
    age = (time.time() - created) if created else 0.0
    if not _pid_alive(pid):
        state["status"] = "lost"
    elif UNIT_LIVENESS_TRUST_SEC > 0 and created and age > UNIT_LIVENESS_TRUST_SEC:
        # Легаси-юнит без метки рождения: «жив» тут значит лишь «номер кем-то занят».
        # Врать «running» нельзя, хоронить без доказательства — тоже.
        state["status"] = "unknown"
        state["liveness"] = (
            frame_language.text('forge.workers.4', v1=f'{pid}', v3=f'{age / 3600:.0f}', v5=f'{UNIT_LIVENESS_TRUST_SEC / 3600:.0f}'))
    else:
        state["status"] = "running"
    return state


def _units(task_id: str, kind: str) -> list[dict]:
    base = _task_dir(task_id) / kind
    if not base.is_dir():
        return []
    # A mkdir or interrupted first atomic write is a logical reservation, not
    # a supervisor. Fencing it with stop.json would poison its later Resume.
    rows = [_unit_state(p) for p in base.iterdir() if p.is_dir() and not (
        kind == 'agents' and not (p / 'request.json').exists() and _empty_reservation(p))]
    rows.sort(key=lambda x: x.get("created", ""), reverse=True)
    return rows


@frame_language.pinned
def _worker_parent(task_id: str, request_path: str) -> tuple[str, dict]:
    """Resolve ancestry from the actual running worker request, never spawned_by/model input."""
    if not request_path:
        return "", {}
    path = Path(request_path).resolve()
    base = (_task_dir(task_id) / "agents").resolve()
    if path.name != "request.json" or path.parent.parent != base:
        raise ValueError(frame_language.text('forge.workers.5'))
    request = _read_json(path)
    if (not isinstance(request, dict) or request.get("task_id") != task_id
            or request.get("id") != path.parent.name):
        raise ValueError(frame_language.text('forge.workers.6'))
    return path.parent.name, request


_CONTEXT_FILE_BYTES = 24 * 1024
_CONTEXT_TOTAL_BYTES = 64 * 1024
_CONTEXT_MAX_FILES = 8
_CONTEXT_STATE_DIRS = {"memory", "state", "logs", "sessions", "transcripts", "private",
                       "secrets", "credentials"}


def _visible_workspace_file(root: Path, relative: str) -> tuple[Path, str]:
    """Read one explicit task workspace source, not runtime/private stores."""
    if not isinstance(relative, str) or len(relative) > 512:
        raise ValueError("use a task-root-relative source path")
    parts = relative.replace("\\", "/").split("/")
    if any(not part or part.startswith(".") or ":" in part or any(ord(c) < 32 for c in part)
           for part in parts) or any(p.casefold() in _CONTEXT_STATE_DIRS for p in parts):
        raise ValueError("selected source must be a visible task workspace path, not runtime/private state")
    name = parts[-1].casefold()
    if name in {"credentials.json", "secrets.json", "secrets.toml", "secrets.yaml", "secrets.yml"} or name.endswith((".pem", ".key", ".pfx", ".p12")):
        raise ValueError("do not attach credentials as worker context")
    canonical = "/".join(parts)
    candidate = root.joinpath(*parts)
    resolved, error = _inside(root, canonical)
    if error or resolved != candidate or any(root.joinpath(*parts[:i]).is_symlink() for i in range(1, len(parts) + 1)):
        raise ValueError("selected source is not a literal path inside the task workspace")
    if not candidate.is_file():
        raise ValueError(f"selected source is not a regular file: {canonical}")
    return candidate, canonical


def _worker_source(root: Path, relative: str) -> tuple[dict, str]:
    """The same path policy applies to attached context and personal observations."""
    candidate, canonical = _visible_workspace_file(root, relative)
    with candidate.open("rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"selected source is not a regular file: {canonical}")
        raw = stream.read(_CONTEXT_FILE_BYTES + 1)
    if len(raw) > _CONTEXT_FILE_BYTES:
        raise ValueError(f"selected source exceeds {_CONTEXT_FILE_BYTES} bytes: {canonical}; inspect it on demand")
    if b"\x00" in raw:
        raise ValueError(f"selected source is not UTF-8 text: {canonical}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"selected source is not UTF-8 text: {canonical}") from exc
    return {"path": canonical, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}, text


def _context_sources(task: dict, root: Path, selections, parent_context: dict | None,
                     *, nested: bool) -> list[dict]:
    if selections is None or selections == []:
        return []
    if task.get("scope") in {"host", "windows"}:
        raise ValueError("selected context sources require the local task workspace")
    if not isinstance(selections, list) or len(selections) > _CONTEXT_MAX_FILES:
        raise ValueError(f"sources must list at most {_CONTEXT_MAX_FILES} exact workspace selections")
    grants = {(row["path"], row["sha256"]) for row in (parent_context or {}).get("sources", [])}
    out, paths, total = [], set(), 0
    for row in selections:
        if (not isinstance(row, dict) or set(row) != {"path", "sha256"}
                or not isinstance(row["path"], str) or not isinstance(row["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])):
            raise ValueError("each source needs a path and full lowercase SHA-256")
        # A worker selects a subset of the exact revisions granted to its own
        # packet. Never open an ungranted path on behalf of a nested spawn.
        if nested and (row["path"], row["sha256"]) not in grants:
            raise ValueError("selected source revision was not granted to the immediate parent")
        metadata, text = _worker_source(root, row["path"])
        if metadata["sha256"] != row["sha256"]:
            raise ValueError(f"selected source revision changed: {metadata['path']}; no worker admitted")
        if metadata["path"] in paths:
            raise ValueError(f"duplicate selected source: {metadata['path']}")
        total += metadata["size_bytes"]
        if total > _CONTEXT_TOTAL_BYTES:
            raise ValueError(f"selected context exceeds {_CONTEXT_TOTAL_BYTES} source bytes")
        paths.add(metadata["path"])
        out.append({**metadata, "text": text})
    return out


def _context_lines(value) -> list[str]:
    return [text for text in value if isinstance(text, str) and text.strip()] if isinstance(value, list) else []


def _ordinary_worker_context(task: dict, root: Path, parents: list[dict], sources) -> dict:
    """Freeze governed task and explicitly scoped evidence at admission, not at dequeue."""
    parent = parents[0] if parents else {}
    inherited = parent.get("worker_context")
    if inherited is not None and (not isinstance(inherited, dict) or inherited.get("schema") != 1):
        raise ValueError("parent has an unsupported worker context schema")
    if parents:
        governing = (inherited or {}).get("governing")
        if governing is not None and (not isinstance(governing, dict)
                                      or governing.get("task_id") != task.get("id")):
            raise ValueError("parent governing contract is not bound to this task")
    else:
        base = str(task.get("base_commit") or "")
        governing = {
            "task_id": task["id"], "source": "task.json at original worker admission",
            "goal": task.get("goal") if isinstance(task.get("goal"), str) else "",
            "success_criteria": _context_lines(task.get("success_criteria")),
            "verify_commands": _context_lines(task.get("verify_commands")),
            "base_commit": base if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base) else "",
            "target": str(task.get("target") or ""), "scope": str(task.get("scope") or "local"),
            "isolation": str(task.get("isolation") or ""),
            "isolation_note": str(task.get("isolation_note") or ""),
        }
    return {"schema": 1, "delegate_pages": 1, "governing": governing,
            "ancestor_path": [p["id"] for p in reversed(parents)],
            "parent_assignment": {"role": parent.get("role"), "phase": parent.get("phase") or "",
                                  "success_criteria": _context_lines(parent.get("success_criteria"))} if parents else None,
            "sources": _context_sources(task, root, sources, inherited, nested=bool(parents))}


def _parent_of(task_id: str, unit_id: str) -> str:
    request = _read_json(_unit_dir(task_id, "agents", unit_id) / "request.json", {}) or {}
    return str(request.get("parent_unit_id") or "")


def _in_subtree(task_id: str, ancestor: str, unit_id: str) -> bool:
    """Fail closed on corrupt/cyclic ancestry; old rows with no parent stay roots."""
    seen: set[str] = set()
    current = unit_id
    while current and current not in seen:
        if current == ancestor:
            return True
        seen.add(current)
        current = _parent_of(task_id, current)
    return False


def _worker_depth(task_id: str, unit_id: str) -> int:
    seen: set[str] = set()
    current = unit_id
    while current and current not in seen:
        seen.add(current)
        current = _parent_of(task_id, current)
    return len(seen)


class FocusChildConflict(ValueError):
    """Durable evidence for a selected unit contradicts its terminal receipt."""


def observe_focus_child(work: dict, task_id: str, agent_id: str, *, strict=False) -> dict | None:
    """None: not a direct child; empty: no usable terminal receipt. Strict names contradictions."""
    if (not isinstance(task_id, str) or not isinstance(agent_id, str)
            or not re.fullmatch(r"code-[0-9a-f]{8}", task_id)
            or not re.fullmatch(r"agent-[0-9a-f]{8}", agent_id)):
        return None
    task = get(task_id) or {}
    origin = task.get("run_context") or {}
    if (task.get("id") != task_id or not isinstance(origin, dict)
            or task.get('linked_work') or task.get('self_review') or task.get('source_update')
            or origin.get("forge_task_id") != task_id or origin.get("scope") != "owner"
            or origin.get("run_id") not in (work.get("run_ids") or ())
            or origin.get("work_id") not in (None, "", work.get("id"))):
        return None
    unit = _unit_dir(task_id, "agents", agent_id)
    request_path = unit / "request.json"
    request = _read_json(request_path)
    if (not isinstance(request, dict) or request.get("parent_unit_id")
            or request.get("self_review") or request.get("source_update")):
        return None

    def conflict(message, fallback=None):
        if strict:
            raise FocusChildConflict(f"{task_id}/{agent_id}: {message}")
        return fallback

    if request.get("id") != agent_id or request.get("task_id", task_id) != task_id:
        return conflict("worker request identity mismatch")
    result_path = unit / "result.json"
    try:
        raw = result_path.read_bytes()
        value = json.loads(raw)
    except (OSError, ValueError, UnicodeError):
        return {}
    status = value.get("status") if isinstance(value, dict) else None
    if not isinstance(status, str) or status not in _TERMINAL_AGENT_STATES:
        return {}
    if (value.get("task_id", task_id) != task_id or value.get("id", agent_id) != agent_id
            or value.get("agent_id", agent_id) != agent_id):
        return conflict("worker result identity mismatch", {})

    generation = value.get("generation")
    request_generation = request.get("generation")
    if generation is not None and not isinstance(generation, str):
        return conflict("invalid worker result generation", {})
    if request_generation and generation != request_generation:
        return conflict("worker result generation differs from request", {})
    if generation:
        checkpoint = _read_json(unit / "checkpoint.json", {})
        if (not isinstance(checkpoint, dict)
                or generation != checkpoint.get("generation", request_generation)
                or checkpoint.get("task_id", task_id) != task_id
                or checkpoint.get("unit_id", agent_id) != agent_id):
            return conflict("worker result generation differs from checkpoint", {})

    stop_path = unit / "stop.json"
    stop = _read_json(stop_path)
    stop_requested = (unit / "stop-request.json").exists()
    sha = hashlib.sha256(raw).hexdigest()
    if isinstance(stop, dict) and stop.get("state") == "settled":
        from forge_outcome import result_stop_issue
        if result_stop_issue(stop_requested, stop, sha):
            return conflict("settled Stop names different result bytes", {})
        if stop.get("generation") and stop["generation"] != generation:
            return conflict("settled Stop names a different generation", {})
    elif stop_requested or stop_path.exists():
        # A verified reboot witness releases custody without deleting the old
        # pending Stop. The original terminal outcome must still match below.
        import forge_recovery
        if not forge_recovery.read_recovery(unit):
            return {}

    queued = request.get("status") == "queued"
    if queued or value.get("never_started"):
        if (not queued or value.get("never_started") is not True or status != "stopped"
                or request.get("supervisor_pid") or generation or (unit / "checkpoint.json").exists()):
            return conflict("queued result does not identify a never-started Stop", {})
        if stop is None:
            return {}

    state = _unit_state(unit)
    if (state.get("status") != status or _result_identity(result_path) != sha
            or _read_json(request_path) != request or _read_json(stop_path) != stop
            or (stop is None and stop_path.exists())
            or (unit / "stop-request.json").exists() != stop_requested):
        return {}
    return {"task_id": task_id, "agent_id": agent_id, "status": status, "result_sha256": sha}


def _result_identity(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


@frame_language.pinned
def _admission_reason(task_id: str, parent_request_path: str = "", *, general: bool = False,
                      waiting: bool = False, executing_process: str = "",
                      before_policy_write: Callable[[], None] | None = None) -> str:
    """Called under the task mutex by every admitting writer, including nested work."""
    task = get(task_id)
    if not task or task.get("status") not in LIVE_TASK_STATUSES:
        return frame_language.text('forge.workers.7')
    if task.get('finish_pending'):
        return frame_language.text('forge.integration.unconfirmed')
    if task.get('coordinator_task_id'):
        coordinator = get(str(task['coordinator_task_id']))
        if not coordinator or coordinator.get('status') not in LIVE_TASK_STATUSES:
            return frame_language.text('forge.workers.117')
        parent_control = _read_json(_task_dir(str(task['coordinator_task_id'])) / 'control.json', {}) or {}
        if parent_control.get('action') in {'stop','pause'}:
            return frame_language.text('forge.workers.118', v1=parent_control['action'])
    if 'max_active_workers' not in task:
        # Pre-team Praxis admitted direct workers without a task cap. Preserve
        # that policy explicitly, never silently clamp retained work to 8.
        if before_policy_write is not None:
            before_policy_write()
        directory = _task_dir(task_id) / 'migrations'
        directory.mkdir(parents=True, exist_ok=True)
        original = _task_file(task_id)
        raw = original.read_bytes() if original.is_file() else json.dumps(task,sort_keys=True).encode()
        digest = hashlib.sha256(raw).hexdigest()
        preimage = directory / ('team-policy-' + digest + '.preimage')
        if not preimage.exists():
            with preimage.open('xb') as stream:
                stream.write(raw)
        task['max_active_workers'] = None
        task['team_policy_version'] = 1
        _save_task(task)
        _atomic_json(directory / ('team-policy-' + digest + '.json'), {
            'schema': 1, 'source_sha256': digest, 'max_active_workers': None,
            'reason': 'preserve uncapped legacy direct-worker policy', 'at': _now()})
        _event(task_id,'team_policy_migrated',max_active_workers=None,
               summary='Legacy task active-slot policy preserved without a new cap')
    control = _read_json(_task_dir(task_id) / "control.json", {}) or {}
    if control.get("action") in {"stop", "pause"}:
        return frame_language.text('forge.workers.8', v1=f"{control['action']}")
    if general and (task.get("self_review") or task.get("source_update")):
        return frame_language.text('forge.workers.9')
    owner = sys.modules.get("localharness.owner_stop") or sys.modules.get("owner_stop")
    if owner is not None and owner.paused():
        return frame_language.text('forge.workers.10')
    if (BASE / "memory" / ".control" / "autonomy-paused.json").exists():
        return frame_language.text('forge.workers.11')
    if (BASE / 'memory' / '.panic').exists():
        return frame_language.text('forge.workers.12')
    parent_id, caller_request = _worker_parent(task_id, parent_request_path)
    # Lending a reader capacity never lends write access.
    if general and caller_request.get('role') in {'scout', 'reviewer'}:
        return frame_language.text('forge.delegate.readonly')
    if caller_request.get('mesh_version') == 1:
        plan = forge_swarm.load(_task_dir(task_id))
        participant = next((n for n in plan.get('nodes', [])
                            if n.get('agent_id') == parent_id and n['id'] == caller_request.get('node_id')), None)
        if not participant or participant.get('mesh_cancel'):
            return 'mesh participant cancelled or replaced'
        if (participant.get('mesh_wait') or {}).get('agent_id') == parent_id and not waiting:
            return 'mesh participant has yielded its execution slot'
    if caller_request.get("supervisor_publication_required") or caller_request.get("checkout_identity"):
        root_error = _worker_root_error(task, caller_request)
        if root_error:
            return root_error
    caller, below = parent_id, ""
    seen: set[str] = set()
    while parent_id and parent_id not in seen:
        seen.add(parent_id)
        directory = _unit_dir(task_id, "agents", parent_id)
        if (directory / "stop.json").exists():
            return frame_language.text('forge.workers.13', v1=f'{parent_id}')
        result_path = directory / "result.json"
        if result_path.exists():
            result = _read_json(result_path)
            # Older workers checkpoint partial observations in result.json.
            # Only explicit live statuses may advance; missing/corrupt/unknown
            # results remain fenced just like settled results.
            if not isinstance(result, dict) or str(result.get("status") or "") not in _LIVE_UNIT_STATES:
                return frame_language.text('forge.workers.14', v1=f'{parent_id}')
        handoff = _read_json(directory / "handoff.json", {}) or {}
        if below and _writer_ended(directory):
            owner_request = _read_json(directory / 'request.json', {}) or {}
            if (not _yielded_to(task_id, parent_id, below)
                    or not _bound_child_wait(directory, owner_request)):
                return frame_language.text('forge.delegate.ancestor', parent=parent_id)
        if handoff.get("state") == "waiting":
            if parent_id == caller:
                if not waiting:
                    return frame_language.text('forge.workers.15', v1=f'{parent_id}', v3=f"{handoff.get('child_unit_id')}")
            elif handoff.get("child_unit_id") != below and caller_request.get("role") == "worker":
                return frame_language.text('forge.workers.16', v1=f'{parent_id}')
        below = parent_id
        parent_id = _parent_of(task_id, parent_id)
    if parent_id:
        return frame_language.text('forge.workers.17')
    return (_shared_writer_reason(task_id, caller, executing_process) if executing_process else _shared_writer_reason(task_id, caller)) if general else ""


@frame_language.pinned
def _shared_writer_reason(task_id: str, caller: str, executing_process: str = "") -> str:
    """General tools obey the same root ownership as worker admission."""
    import forge_roots
    foreign = forge_roots.foreign_writer_reason(sys.modules[__name__], task_id)
    if foreign:
        return foreign
    writers = []
    for row in _units(task_id, "agents"):
        unit = str(row["id"])
        if row.get("role") != "worker" or unit == caller:
            continue
        active = row.get("status") in (_LIVE_UNIT_STATES | {"unknown"})
        active = active or (row.get("status") in (_TERMINAL_AGENT_STATES | {"lost"})
                            and not _root_released(task_id, unit)
                            and not _writer_ended(_unit_dir(task_id, "agents", unit)))
        if active and not (caller and _yielded_to(task_id, unit, caller)):
            writers.append(unit)
    # Detached jobs own the root even when the caller is their parent. Polling
    # and Stop remain available; starting another writer must wait for exit.
    for kind in ("processes", "verifications"):
        writers.extend(str(row["id"]) for row in _units(task_id, kind)
                       if not (kind == "processes" and str(row["id"]) == executing_process) and not row.get('custody_recovered') and row.get("status") not in (_TERMINAL_AGENT_STATES | {
                           "passed", "passed_with_skips", "stale"}))
    return frame_language.text('forge.workers.18') + ",".join(writers) if writers else ""


def _checkout_identity(task: dict) -> list[list[int]]:
    root = Path(task["root"])
    checkout = task.get("worktree_root")
    paths = (root, Path(checkout), Path(checkout) / ".git") if checkout else (root,)
    observations = [path.stat(follow_symlinks=False) for path in paths]
    return [[info.st_dev, info.st_ino] for info in observations]


def _worker_root_error(task: dict, request: dict) -> str:
    raw = task.get("root") or ""
    scope = task.get("scope")
    if task.get("device_id"):
        return "" if raw and request.get("root") == raw else "remote_worker_root_mismatch"
    if scope in {"host", "windows"}:
        absolute = PureWindowsPath(raw).is_absolute() if scope == "windows" else raw.startswith("/")
        return "" if absolute and request.get("root") == raw else "worker root no longer matches the remote task"
    root = Path(raw)
    checkout = task.get("worktree_root")
    if (not root.is_absolute() or Path(request.get("root") or "") != root
            or root.resolve() != root or not root.is_dir()):
        return "worker root no longer matches the task's admitted directory"
    if checkout:
        worktree = Path(checkout)
        if worktree.resolve() != worktree or not root.is_relative_to(worktree):
            return "worker root escaped its admitted worktree"
    expected = request.get("checkout_identity")
    if expected is not None:
        try:
            if expected == _checkout_identity(task):
                return ""
        except OSError:
            pass
        return "worker checkout identity changed since admission"
    return ""


def _published_worker_owner(request: dict) -> bool:
    if not request.get("supervisor_publication_required"):
        return True
    import forge_liveness
    pid = os.getpid()
    identity = request.get("process_identity") or {}
    return (request.get("status") == "running" and request.get("supervisor_pid") == pid
            and bool(identity.get("birth")) and identity == forge_liveness.capture(pid))


def _worker_control_unlocked(request_path: str | Path) -> dict:
    path = Path(request_path).resolve()
    request = _read_json(path, {}) or {}
    if not _published_worker_owner(request):
        return {"allowed": False, "reason": "supervisor_identity_mismatch"}
    reason = _admission_reason(str(request.get("task_id") or ""), str(path))
    return {"allowed": not reason, "reason": reason}


@frame_language.pinned
def worker_control(request_path: str | Path) -> dict:
    path = Path(request_path).resolve()
    request = _read_json(path, {}) or {}
    task_id = str(request.get("task_id") or "")
    try:
        with _mutation_lock(task_id):
            return _worker_control_unlocked(path)
    except (ValueError, OSError, TimeoutError) as exc:
        return {"allowed": False, "reason": frame_language.text('forge.workers.19', v1=f'{exc}')}


def _agent_snapshot(task_id: str, unit_id: str, state: dict | None = None) -> dict:
    directory = _unit_dir(task_id, "agents", unit_id)
    row = state if state is not None else (_unit_state(directory) if directory.is_dir() else {"status": "lost"})
    digest = _result_identity(directory / "result.json")
    decisions = [value for file in sorted(directory.glob("disposition-*.json"))
                 if isinstance(value := _read_json(file), dict)]
    parent = str(row.get("parent_unit_id") or "")
    current = [d for d in decisions if d.get("result_sha256") == digest
               and str(d.get("parent_unit_id") or "") == parent]
    current.sort(key=lambda d: (int(d.get("revision") or 1), str(d.get("at") or "")))
    return {**row, "result_sha256": digest, "request_sha256": _result_identity(directory / "request.json"),
            "dispositions": decisions,
            "current_disposition": current[-1] if current else {}}


def _worker_tree(task_id: str) -> list[dict]:
    rows = _units(task_id, "agents")
    for row in rows:
        unit = str(row["id"])
        directory = _unit_dir(task_id, "agents", unit)
        row["parent_unit_id"] = str(row.get("parent_unit_id") or "")
        row.update(_agent_snapshot(task_id, unit))
        stop = _read_json(directory / "stop.json")
        if isinstance(stop, dict):
            row["stop_receipt"] = stop
    return rows


@frame_language.pinned
def _unit_counts(rows: list[dict]) -> str:
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get("status") or "?")
        counts[status] = counts.get(status, 0) + 1
    return ", ".join(f"{k} {v}" for k, v in counts.items()) or frame_language.text('forge.lifecycle.143')


def _windows_job_name() -> str:
    import forge_windows_custody
    return forge_windows_custody.new_job_name()


@frame_language.pinned
def _windows_stop(directory: Path, *, settle_stop: bool = False) -> str | None:
    """A bound Windows unit must settle its exact Job, never fall back to PID.

    `settle_stop`: the caller is the Stop itself, so a receipt it left pending or
    unresolved is answered by the proof that shows the tree extinct."""
    import forge_recovery
    recovery = forge_recovery.read_recovery(directory)
    if recovery:
        return f"{directory.name}: {recovery['outcome']}"
    if os.name == 'nt' and (directory/'custody-reboot-witness.json').exists():
        return frame_language.text('forge.execution.45', v0=f'{directory.name}')
    if os.name != 'nt' or not (directory/'windows-job.json').exists():
        return None
    try:
        import forge_windows_custody
        proof = forge_windows_custody.reconcile(sys.modules[__name__], directory,
                                                settle_stop=settle_stop)
        binding = _read_json(directory/'windows-job.json', {}) or {}
        local = _RUNNERS.get(int(binding.get('pid') or 0))
        if (local is not None and hasattr(local, 'custody_identity')
                and local.custody_identity().get('job_name') == binding.get('job_name')
                and local.poll() is not None):
            _RUNNERS.pop(int(binding['pid']), None)
        return f"{directory.name}: {proof['outcome']}"
    except (OSError, ValueError, TypeError, KeyError, TimeoutError) as exc:
        note = frame_language.text('forge.execution.46', v1=f'{exc}')
        with _mutation_lock(directory.parents[1].name):
            _atomic_json(directory/'stop.json', {'state': 'unresolved', 'observed_at': _now(), 'note': note})
        return f"{directory.name}: {note}"


class _RunnerStartedBeforeError(OSError):
    def __init__(self, pid: int, cause: Exception):
        super().__init__(f"runner {pid} was spawned before {type(cause).__name__}")
        self.pid = pid


def _spawn_runner(script: Path, request: Path, supervisor_log: Path) -> int:
    supervisor_log.parent.mkdir(parents=True, exist_ok=True)
    fh = supervisor_log.open("a", encoding="utf-8")
    kwargs: dict[str, Any] = {"cwd": str(REPO), "stdout": fh, "stderr": subprocess.STDOUT,
                              "stdin": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        task = get(request.parent.parents[1].name) or {}
        local_windows = (os.name == 'nt' and task.get('scope', 'self') == 'self'
                         and not task.get('device_id') and not (_read_json(request, {}) or {}).get('remote'))
        if local_windows:
            from command_process import CommandProcess
            import forge_windows_custody
            proc = CommandProcess([sys.executable, str(script), '--request', str(request)],
                                  defer_start=True, windows_job_name=_windows_job_name(), **kwargs)
            try:
                forge_windows_custody.bind(sys.modules[__name__], request.parent, proc)
                proc.admit()
            except BaseException as exc:
                # A deferred Job can already have a durable binding, even
                # though PID publication has not started. Preserve custody.
                try:
                    stopped, _ = proc.stop_tree()
                except Exception as stop_error:
                    _RUNNERS[proc.pid] = proc
                    raise _RunnerStartedBeforeError(proc.pid, stop_error) from exc
                if stopped and not (request.parent / forge_windows_custody.BINDING).exists():
                    # The thread never passed its suspended launch gate.
                    # No Job or PID was published and exit is confirmed.
                    raise
                if not stopped:
                    _RUNNERS[proc.pid] = proc
                raise _RunnerStartedBeforeError(proc.pid, exc) from exc
        else:
            proc = subprocess.Popen([sys.executable, str(script), "--request", str(request)], **kwargs)
    except BaseException:
        try:
            fh.close()
        except OSError:
            pass  # Preserve the original pre-spawn failure.
        raise
    pid = proc.pid
    try:
        _RUNNERS[pid] = proc
        fh.close()
    except Exception as exc:
        # All failures after a successful Popen must carry the live PID.
        raise _RunnerStartedBeforeError(pid, exc) from exc
    return pid


def _tail(path: Path, chars: int = 8000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return text[-chars:]
    except OSError:
        return ""


def _proc_cmdline(pid: int) -> str:
    """Командная строка процесса одной строкой (/proc/<pid>/cmdline, NUL → пробел).

    Второй способ доказать тождество, когда метки рождения нет: наши супервизоры
    запускаются как `python forge_worker.py --request <путь к request.json этого юнита>`,
    а путь уникален. Посторонний процесс, случайно занявший тот же номер, такой строки
    не имеет."""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
            return fh.read().decode("utf-8", "replace").replace("\0", " ").strip()
    except Exception:
        return ""


@frame_language.pinned
def _kill_identity(pid: int, started_at: str = "", expect: str = "") -> str:
    """Тот ли это процесс, что мы завели? Пусто = доказано, иначе — честный отказ.

    ⚠ 27.07, находка верификации. Метку рождения юнита мы уже пишем (`_unit_state`,
    `forge_process.state.json`), но убийство шло по ГОЛОМУ номеру: `killpg` в контейнере,
    где номера переиспользуются первым же спавном (26.07 /proc/10 после рестарта занял
    новый python), мог снести группу постороннего процесса. Порядок доказательств:
      1. живой Popen в _RUNNERS — ядро держит номер за нами, пока мы его не пожали;
      2. метка рождения совпала;
      3. метки нет, но командная строка содержит наш уникальный путь запроса.
    Ни одно не сработало — не убиваем вслепую и говорим, что доказать нечем (это не
    запрет: в отказе сказано, чем посмотреть и как остановить руками).
    На Windows /proc нет, метка пустая — поведение остаётся прежним."""
    local = _RUNNERS.get(int(pid))
    if local is not None and local.poll() is None:
        return ""
    born = _proc_started_at(pid)
    if not born:
        # Номера уже нет (killpg сам скажет «уже завершён») либо ядро метки не даёт —
        # доказывать нечего и незачем.
        return ""
    if started_at:
        if born == started_at:
            return ""
        return (frame_language.text('forge.execution.47', v1=f'{pid}', v3=f'{born}', v5=f'{started_at}'))
    if expect and expect in _proc_cmdline(pid):
        return ""
    return (frame_language.text('forge.execution.48', v1=f'{pid}', v3=f'{pid}', v5=f'{pid}'))


def _group_live_members(pgid: int) -> bool | None:
    """Process-group census; None means it cannot prove the group empty.

    A leader may exit while its foreground command keeps running in the SAME
    group. Zombies cannot execute; an unreadable member cannot certify exit.
    """
    if sys.platform == "darwin":
        # Hélène packages this override for macOS too. A Linux-only /proc scan
        # would make every Mac stop indeterminate. ps reports all process groups;
        # failure or an unparseable line is uncertainty, never an empty group.
        try:
            result = subprocess.run(["ps", "-A", "-o", "pgid=", "-o", "stat="],
                                    capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        uncertain = False
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) != 2 or not fields[0].isdigit():
                uncertain = True
                continue
            if int(fields[0]) == pgid and fields[1][:1].upper() not in {"Z", "X"}:
                return True
        return None if uncertain else False
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return None
    uncertain = False
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
            state, group = fields[0], int(fields[2])
        except FileNotFoundError:
            continue  # departed between directory scan and read
        except (OSError, IndexError, ValueError):
            uncertain = True
            continue
        if group == pgid and state not in {b"Z", b"X"}:
            return True
    return None if uncertain else False


class KillTreeReply(str):
    """Private current-producer evidence; display prose is never termination proof."""
    def __new__(cls, message: str, *, status: str):
        if status not in {"stopped", "already_exited", "unknown", "not_applicable"}:
            raise ValueError("invalid private termination status")
        value = str.__new__(cls, message)
        value.termination = status
        return value


def _kill_tree_state(reply) -> str:
    return reply.termination if isinstance(reply, KillTreeReply) else "unknown"


@frame_language.pinned
def _kill_tree(pid: int, started_at: str = "", *, expect: str = "") -> str:
    if not pid:
        return KillTreeReply(frame_language.text('forge.execution.49'), status='unknown')
    doubt = _kill_identity(pid, started_at, expect)
    if doubt:
        return KillTreeReply(doubt, status='unknown')
    # Окно между TERM и KILL — то же место, где номер может уйти другому: наш умер от
    # TERM, ядро отдало номер, и голое «жив?» отправило бы SIGKILL уже постороннему.
    born = started_at or _proc_started_at(pid)
    try:
        if os.name == "nt":
            # 20.09: returncode обязателен. taskkill молчит успехом и в случае отказа:
            # rc=1 (доступ запрещён) или rc=128 (не найден) прежде выглядели как «остановлен».
            # Издание: вывод taskkill читаем как UTF-8 с заменой — на русской консоли
            # (cp866) он иначе падал UnicodeDecodeError.
            from hand_transport import process_pin
            import psutil
            try:
                # Hold the native handle throughout taskkill. A replacement with
                # the same PID cannot pass a stale or absent birth check.
                with process_pin(pid) as (_, created, live):
                    if started_at != "native:" + repr(created) or not live():
                        return KillTreeReply("process_identity_unconfirmed", status="unknown")
                    proc = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                          capture_output=True, text=True, encoding="utf-8",
                                          errors="replace", timeout=15)
            except (psutil.NoSuchProcess, ProcessLookupError):
                return KillTreeReply(frame_language.text('forge.execution.51'), status="already_exited")
            except (psutil.Error, OSError):
                return KillTreeReply("process_identity_unconfirmed", status="unknown")
            rc = int(proc.returncode)
            if rc == 0:
                return KillTreeReply(frame_language.text('forge.execution.50'), status='stopped')
            if rc == 128:
                return KillTreeReply(frame_language.text('forge.execution.51'), status='already_exited')
            detail = (proc.stderr or proc.stdout or "").strip()[:120]
            return KillTreeReply(frame_language.text('forge.execution.52', v1=f'{rc}', v3=f'{detail}').rstrip(": "), status='unknown')
        else:
            os.killpg(pid, signal.SIGTERM)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                group_live = _group_live_members(pid)
                if group_live is False:
                    return KillTreeReply(frame_language.text('forge.execution.53'), status='stopped')
                # A transient unreadable /proc row is uncertainty, not a
                # terminal verdict. Use the existing bounded census window.
                time.sleep(.05)
            group_live = _group_live_members(pid)
            if group_live is True:
                # The original group still exists; even if its leader exited,
                # its foreground descendants can ignore TERM.
                fresh_doubt = _kill_identity(pid, born, expect)
                if fresh_doubt:
                    return KillTreeReply(frame_language.text('forge.execution.54', v1=f'{fresh_doubt}'), status='unknown')
                os.killpg(pid, signal.SIGKILL)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    group_live = _group_live_members(pid)
                    if group_live is False:
                        return KillTreeReply(frame_language.text('forge.execution.55'), status='stopped')
                    time.sleep(.05)
                group_live = _group_live_members(pid)
                if group_live is False:
                    return KillTreeReply(frame_language.text('forge.execution.56'), status='stopped')
                if group_live is None:
                    return KillTreeReply(frame_language.text('forge.execution.57'), status='unknown')
                return KillTreeReply(frame_language.text('forge.execution.58'), status='unknown')
            if group_live is False:
                return KillTreeReply(frame_language.text('forge.execution.59'), status='stopped')
            return KillTreeReply(frame_language.text('forge.execution.60'), status='unknown')
    except ProcessLookupError:
        return KillTreeReply(frame_language.text('forge.execution.61'), status='already_exited')
    except Exception as exc:
        return KillTreeReply(frame_language.text('forge.execution.62', v1=f'{type(exc).__name__}', v3=f'{exc}'), status='unknown')


@frame_language.pinned
def process(task_id: str, action: str, process_id: str = "", command: str = "",
            cwd: str = ".", name: str = "", timeout: int = 0, tail: int = 8000,
            _parent_request_path: str = "", argv: list | None = None) -> str:
    action = str(action or "list").strip().lower()
    if argv is not None:
        # Two request languages: command is a shell string, argv one exact program.
        import command_execution
        reason = ""
        if action != "start":
            reason = frame_language.text('forge.execution.111')
        elif str(command or "").strip():
            reason = frame_language.text('forge.execution.112')
        else:
            try:
                argv = command_execution.validate_argv(argv)
            except command_execution.ArgvRefusal as exc:
                reason = str(exc)
        if reason:
            tool_report.note(outcome="refused")
            return frame_language.text('forge.execution.113', v1=f'{reason}')
    if action == "start":
        try:
            with _mutation_lock(task_id) as beat:
                reason = _admission_reason(task_id, _parent_request_path, general=True)
                if reason:
                    return frame_language.text('forge.execution.114', v1=f'{reason}')
                parent, _ = _worker_parent(task_id, _parent_request_path)
                beat(lease_sec=120)
                return _process_unlocked(task_id, action, process_id, command, cwd, name, timeout, tail,
                                         parent_unit_id=parent, argv=argv)
        except (TimeoutError, ValueError) as exc:
            return frame_language.text('forge.execution.115', v1=f'{exc}')
    return _process_unlocked(task_id, action, process_id, command, cwd, name, timeout, tail)


@frame_language.pinned
def _process_unlocked(task_id: str, action: str, process_id: str = "", command: str = "",
            cwd: str = ".", name: str = "", timeout: int = 0, tail: int = 8000,
            parent_unit_id: str = "", argv: list[str] | None = None) -> str:
    task, root, err = _control_root(task_id, action)
    if err:
        return err
    assert root is not None
    action = str(action or "list").strip().lower()
    if argv is not None and _remote_client(task or {}) is not None:
        tool_report.note(outcome="refused", target=str(root))
        return (frame_language.text('forge.execution.63', v1=f"{(task or {}).get('scope') or 'remote'}"))
    if action in {'poll','stop'} and process_id:
        directory = _unit_dir(task_id,'processes',process_id)
        import forge_recovery
        if forge_recovery.read_recovery(directory):
            return json.dumps(_unit_state(directory), ensure_ascii=False)
    remote = _remote_client(task or {})
    if remote is not None:
        if action == 'start':
            import forge_remote_run
            value = forge_remote_run.start_unlocked(sys.modules[__name__], task, command, cwd, timeout,
                                                    parent_unit_id=parent_unit_id, name=name)
            return json.dumps(value, ensure_ascii=False)
        if action == 'list':
            # Only task-owned identities may be handed back to poll/stop.
            return json.dumps(_units(task_id, 'processes'), ensure_ascii=False)
        directory = _unit_dir(task_id, "processes", process_id) if process_id else None
        if directory is not None and (_read_json(directory / 'request.json', {}) or {}).get('remote'):
            if action not in {'poll', 'stop'}: return 'action: poll | stop'
            import forge_remote_run
            return json.dumps(forge_remote_run.refresh(sys.modules[__name__], directory, task, stop=action=='stop'), ensure_ascii=False)
        with _remote_observations(task or {}):
            out = remote.process(
                str(root), action, operation_id=process_id, command=command, cwd=cwd,
                name=name, timeout=timeout, tail=tail,
            )
        if action in {"start", "stop"}:
            _event(task_id, f"{task.get('scope')}_process_{action}", process_id=process_id,
                   command=command, summary=out[:300])
        return out
    if action == "list":
        rows = _units(task_id, "processes")
        return "\n".join(f"{r['id']} [{r.get('status')}] {r.get('name') or r.get('command')}"
                          for r in rows[:30]) or frame_language.text('forge.execution.65')
    if action == "start":
        command = shlex.join(argv) if argv is not None else str(command or "").strip()
        if not command:
            return frame_language.text('forge.execution.66')
        place, path_err = _inside(root, cwd)
        if path_err or place is None or not place.is_dir():
            if argv is not None:
                tool_report.note(outcome="refused", target=str(root))
            return path_err or frame_language.text('forge.execution.67', v1=f'{cwd}')
        typed = {}
        if argv is not None:
            import command_execution
            program = command_execution.resolve_program(argv[0], place)
            if program is None:
                tool_report.note(outcome="refused", target=str(place))
                return (frame_language.text('forge.execution.68', v1=f'{argv[0]!r}'))
            typed = {"argv": list(argv), "program": program}
        unit_id = _id("proc")
        d = _unit_dir(task_id, "processes", unit_id)
        request = {
            "id": unit_id, "task_id": task_id, "name": str(name or "").strip(),
            "command_custody": "group-v1",
            "parent_unit_id": parent_unit_id,
            "command": command, **typed, "cwd": str(place), "cwd_space": "local", "timeout": max(0, int(timeout or 0)),
            "created": _now(), "status": "starting",
        }
        req = d / "request.json"
        _atomic_json(req, request)
        try:
            pid = _spawn_runner(REPO / "forge_process.py", req, d / "supervisor.log")
        except _RunnerStartedBeforeError as exc:
            pid = exc.pid
            log.warning('process supervisor started with a log-close error: %s', exc)
        except Exception as exc:
            _atomic_json(d / "result.json", {"status": "error", "error": f"{type(exc).__name__}: {exc}"})
            return frame_language.text('forge.execution.69', v1=f'{type(exc).__name__}', v3=f'{exc}')
        # Метка рождения супервизора рядом с его номером: без неё «жив ли он»
        # отвечается по одному номеру, а номера в контейнере переиспользуются
        # первым же спавном (см. _unit_state).
        request.update(supervisor_pid=pid, supervisor_started_at=_proc_started_at(pid),
                       status="running")
        _atomic_json(req, request)
        _event(task_id, "process_started", process_id=unit_id, command=command,
               summary=f"{unit_id} pid={pid} {name or command[:80]}")
        return frame_language.text('forge.execution.71', v1=f'{unit_id}', v3=f'{pid}', v5=f'{place}')
    d = _unit_dir(task_id, "processes", process_id)
    if not d.is_dir():
        return frame_language.text('forge.execution.72', v1=f'{process_id}')
    state = _unit_state(d)
    if action == "poll":
        log_tail = _tail(d / "command.log", max(500, min(int(tail or 8000), 30000)))
        return _cap(json.dumps({k: v for k, v in state.items() if k not in {"command"}},
                               ensure_ascii=False, indent=2) + "\n--- log ---\n" + (log_tail or frame_language.text('forge.execution.73')), 32000)
    if action == "stop":
        # A terminal result that predates this Stop wins. Do not mint an
        # unresolved receipt and then try to signal a reused PID (or a unit
        # whose child PID was never published): that would hide the already
        # recorded result from poll/finish indefinitely. An EARLIER unresolved
        # stop is different: it must still prove its own tree quiescent.
        recovered = _windows_stop(d, settle_stop=True)
        if recovered is not None:
            return recovered
        prior = _read_json(d / "result.json")
        previous_stop = _read_json(d / "stop.json")
        if isinstance(prior, dict) and not (
                isinstance(previous_stop, dict) and previous_stop.get("state") == "unresolved"):
            return frame_language.text('forge.execution.74', v0=f'{process_id}', v2=f"{prior.get('status') or 'unknown'}")
        _atomic_json(d / "stop.json", {"state": "unresolved", "requested": _now(),
                                        "note": frame_language.text('forge.execution.75')})
        request = _read_json(d / 'request.json', {}) or {}
        owner_is_here = int(request.get('supervisor_pid') or 0) in _RUNNERS
        if (request.get('command_custody') == 'group-v1'
                or (request.get('command_custody') == 'foreground-group-v1' and not owner_is_here)):
            # The independent supervisor owns an unreaped group/job handle.
            # Ask that owner to stop; a child PID (possibly a zombie shell)
            # cannot replace its authority over the remaining descendants.
            _atomic_json(d / 'stop-request.json', {'requested': _now()})
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                outcome = _read_json(d / 'result.json')
                if isinstance(outcome, dict):
                    _atomic_json(d / 'stop.json', {'state':'settled', 'settled':_now(),
                                                 'note':frame_language.text('forge.execution.76')})
                    return frame_language.text('forge.execution.77', v0=f'{process_id}')
                time.sleep(.05)
            return frame_language.text('forge.execution.78', v0=f'{process_id}')
        # A completion between the first read and the durable stop marker is
        # still natural completion: no signal has been sent. Resolve our own
        # marker before any PID lookup can misidentify its recycled number.
        raced_result = _read_json(d / "result.json")
        if isinstance(raced_result, dict) and not (
                isinstance(previous_stop, dict) and previous_stop.get("state") == "unresolved"):
            _atomic_json(d / "stop.json", {"state": "settled", "settled": _now(),
                                            "note": frame_language.text('forge.execution.79')})
            return frame_language.text('forge.execution.80', v0=f'{process_id}', v2=f"{raced_result.get('status') or 'unknown'}")
        runtime = _read_json(d / "state.json", {}) or {}
        child_pid = int(runtime.get("child_pid") or 0)
        # Метки рождения пишет сам супервизор (forge_process.py); у команды доказательство
        # второго рода — её собственная командная строка под `sh -c`.
        foreground = runtime.get("foreground") is True
        if foreground:
            # This unit has NO independent supervisor: both recorded PIDs are
            # the same shell. Never wait/reap it, then signal its recycled PID
            # through the generic worker route. Keep the original Popen until
            # we can either stop its tree or report unresolved uncertainty.
            local = _RUNNERS.get(child_pid)
            if local is not None and int(state.get("supervisor_pid") or 0) == child_pid:
                stopped, detail = _stop_foreground(local)
                child_msg = KillTreeReply(frame_language.text('forge.execution.81') if stopped else frame_language.text('forge.execution.82', v1=f'{detail}'), status="stopped" if stopped else "unknown")
            else:
                child_msg = frame_language.text('forge.execution.83')
            wrapper_msg = KillTreeReply(frame_language.text('forge.execution.84'), status="not_applicable")  # foreground shell is the child above
        else:
            child_msg = (_kill_tree(child_pid, str(runtime.get("child_started_at") or ""),
                                    expect=str(state.get("command") or ""))
                         if child_pid else frame_language.text('forge.execution.85'))
            supervisor_pid = int(state.get("supervisor_pid") or 0)
            supervisor_born = str(state.get("supervisor_started_at") or "")
            local = _RUNNERS.get(supervisor_pid)
            if local is not None:
                try:
                    local.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            wrapper_msg = (_kill_tree(supervisor_pid, supervisor_born, expect=str(d / "request.json"))
                           if _pid_alive(supervisor_pid, supervisor_born) else KillTreeReply(frame_language.text('forge.execution.86'), status="already_exited"))
        msg = frame_language.text('forge.execution.87', v1=f'{child_msg}', v3=f'{wrapper_msg}')
        if _kill_tree_state(child_msg) not in {"stopped", "already_exited"} or _kill_tree_state(wrapper_msg) not in {
                "stopped", "already_exited", "not_applicable"}:
            _atomic_json(d / "stop.json", {"state": "unresolved", "requested": _now(),
                                            "note": msg})
            _event(task_id, "process_stop_unconfirmed", process_id=process_id,
                   summary=f"{process_id}: {msg}")
            return frame_language.text('forge.execution.88', v0=f'{process_id}', v2=f'{msg}')
        # Natural completion wins: a late Stop is not permission to erase it.
        # Missing child PID cannot prove that the supervisor never spawned one.
        prior = _read_json(d / "result.json")
        if not isinstance(prior, dict):
            _atomic_json(d / "result.json", {"status": "stopped", "stopped": _now(),
                                             "note": msg, "code": None})
        _atomic_json(d / "stop.json", {"state": "settled", "settled": _now(), "note": msg})
        _event(task_id, "process_stopped", process_id=process_id, summary=f"{process_id}: {msg}")
        return f"{process_id}: {msg}"
    return "action: start | poll | stop | list"


@frame_language.pinned
def verify(task_id: str, action: str = "plan", verification_id: str = "",
           commands: str = "", full: bool = False, max_parallel: int = 4,
           timeout: int = 900, tail: int = 12000, _parent_request_path: str = "") -> str:
    action = str(action or "plan").strip().lower()
    if action == "start":
        try:
            with _mutation_lock(task_id) as beat:
                reason = _admission_reason(task_id, _parent_request_path, general=True)
                if reason:
                    return frame_language.text('forge.execution.116', v1=f'{reason}')
                parent, _ = _worker_parent(task_id, _parent_request_path)
                beat(lease_sec=60)
                return _verify_unlocked(task_id, action, verification_id, commands, full,
                                        max_parallel, timeout, tail, parent_unit_id=parent)
        except (TimeoutError, ValueError) as exc:
            return frame_language.text('forge.execution.117', v1=f'{exc}')
    return _verify_unlocked(task_id, action, verification_id, commands, full,
                            max_parallel, timeout, tail)


def _reserve_verification(task, root, req, request):
    # A stand may have a disjoint physical root. Serialize its first trace
    # with the coordinator's last idle check, not with the whole process.
    owner = task.get('coordinator_task_id')
    rid = task.get('coordinator_review_id')
    if owner or rid:
        import forge_review
        if not owner or not rid or owner == task['id']:
            raise ValueError(frame_language.text('forge.review.stand_changed'))
        forge_review._task_directory(owner)
        with _task_mutation_lock(owner, timeout=1, create_task_dir=False):
            folder, record = forge_review._record(owner, rid)
            stand = record.get('verification') or {}
            expected = str(folder / 'verification' / 'work')
            if stand.get('task_id') != task['id'] or stand.get('root') != expected or str(root) != expected:
                raise ValueError(frame_language.text('forge.review.stand_changed'))
            # The first control check preceded planning and the parent mutex.
            if reason := _admission_reason(owner):
                raise ValueError(reason)
            forge_review._resume_work(owner)
            _atomic_json(req, request)
            return
    _atomic_json(req, request)


@frame_language.pinned
def _verify_unlocked(task_id: str, action: str = "plan", verification_id: str = "",
           commands: str = "", full: bool = False, max_parallel: int = 4,
           timeout: int = 900, tail: int = 12000, parent_unit_id: str = "") -> str:
    """Plan and supervise a durable test/build/lint matrix."""
    task, root, err = _control_root(task_id, action)
    if err:
        return err
    assert task is not None and root is not None
    action = str(action or "plan").strip().lower()
    if action in {'poll', 'stop'} and verification_id:
        directory = _unit_dir(task_id, 'verifications', verification_id)
        import forge_recovery
        if forge_recovery.read_recovery(directory):
            return json.dumps(_unit_state(directory), ensure_ascii=False)
    remote = _remote_client(task)
    if action == "list":
        import forge_activity
        rows = _units(task_id, "verifications")
        own = [
            f"{row['id']} [{row.get('status')}] passed={row.get('passed', 0)} failed={row.get('failed', 0)}"
            f" task={task_id} created={row.get('created') or '?'} finished={row.get('finished') or '?'}"
            f" tree={row.get('tree_sha') or '?'}"
            for row in rows[:30]
        ]
        stands = forge_activity.linked_stands(task_id)
        return "\n".join((own[:1] or [frame_language.text('forge.execution.91')]) + stands + own[1:])
    if action in {"plan", "start"}:
        if remote is not None:
            with _remote_observations(task):
                raw_plan = remote.workspace_inspect(
                    str(root), "checks", base=str(task.get("base_commit") or "")
                )
            try:
                plan = json.loads(raw_plan)
            except ValueError:
                return frame_language.text('forge.execution.92', v1=f'{raw_plan[:2000]}')
        else:
            plan = forge_intelligence.verification_plan(
                root, str(task.get("base_commit") or ""), full=bool(full)
            )
        if commands.strip():
            custom = []
            for index, command in enumerate(line.strip() for line in commands.splitlines() if line.strip()):
                custom.append({"id": f"custom-{index + 1}", "command": command, "cwd": ".",
                               "kind": "check", "source": "owner", "scope": "explicit"})
            plan["checks"] = custom
        _atomic_json(_task_dir(task_id) / "verification-plan.json", plan)
        if action == "plan":
            return _cap(json.dumps(plan, ensure_ascii=False, indent=2), 30000)
        if not plan.get("checks"):
            return frame_language.text('forge.execution.93')
        # 06.10, дедуп верификации (PR oro/forge-contract-0610): команды, уже зелёные на
        # ЭТОМ ЖЕ дереве, повторно не гоняются — supervisor пишет расписку skip. Место —
        # здесь, ДО спавна: решение видимо в запросе и событии, а не внутри чёрного ящика.
        # Remote-корни не дедупим: их дерево этот процесс не меряет.
        tree_sha = "" if remote is not None else _task_tree_sha(root)
        checks_dedup, dedup_notes = _dedup_against_green(task_id, tree_sha, plan["checks"])
        skipped_now = sum(1 for row in checks_dedup if row.get("skip"))
        unit_id = _id("verify")
        d = _unit_dir(task_id, "verifications", unit_id)
        request = {
            "id": unit_id, "task_id": task_id, "root": str(root),
            "verification_custody": "check-tree-v1", "root_binding": task.get('root_binding') or {},
            "goal": str(task.get("goal") or ""), "device_id": str(task.get("device_id") or ""),
            "scope": str(task.get("scope") or "self") if remote is not None else "self",
            "checks": checks_dedup,
            # Дерево, на котором гоняется матрица: без него следующий заход не отличит
            # «то же дерево, можно не гонять» от «новое — обязано доказать себя заново».
            "tree_sha": tree_sha,
            "max_parallel": max(1, min(int(max_parallel or 4), 8)),
            "parent_unit_id": parent_unit_id,
            "timeout": max(0, int(timeout or 0)), "created": _now(), "status": "starting",
        }
        req = d / "request.json"
        _reserve_verification(task, root, req, request)
        try:
            pid = _spawn_runner(REPO / "forge_verify.py", req, d / "supervisor.log")
        except _RunnerStartedBeforeError as exc:
            pid = exc.pid
            log.warning('verification supervisor started with a log-close error: %s', exc)
        except Exception as exc:
            _atomic_json(d / "result.json", {"status": "error", "error": f"{type(exc).__name__}: {exc}"})
            return frame_language.text('forge.execution.94', v1=f'{type(exc).__name__}', v3=f'{exc}')
        # Метка рождения супервизора рядом с его номером: без неё «жив ли он»
        # отвечается по одному номеру, а номера в контейнере переиспользуются
        # первым же спавном (см. _unit_state).
        request.update(supervisor_pid=pid, supervisor_started_at=_proc_started_at(pid),
                       status="running")
        _atomic_json(req, request)
        _event(task_id, "verification_started", verification_id=unit_id,
               summary=f"{unit_id}: {len(plan['checks'])} checks, parallel={request['max_parallel']}"
                       + (frame_language.text('forge.execution.96', v1=f'{skipped_now}', v3=f'{tree_sha[:10]}')
                          if skipped_now else ""))
        for note in dedup_notes:
            _event(task_id, "verification_dedup", verification_id=unit_id, summary=note)
        reply = (frame_language.text('forge.execution.97', v1=f'{unit_id}', v3=f"{len(plan['checks'])}", v5=f"{request['max_parallel']}"))
        if skipped_now:
            reply += (frame_language.text('forge.execution.98', v1=f'{skipped_now}', v3=f'{tree_sha[:10]}'))
        return reply + frame_language.text('forge.execution.99')
    d = _unit_dir(task_id, "verifications", verification_id)
    if not d.is_dir():
        return frame_language.text('forge.execution.100', v1=f'{verification_id}')
    state = _unit_state(d)
    if action == "poll":
        result = _read_json(d / "result.json") or _read_json(d / "state.json", {}) or state
        if state.get('custody_recovered'):
            result = {**result, 'status': state['status'], 'custody_recovered': True,
                      'liveness': state.get('liveness')}
        elif state.get("status") == "unknown":
            result = {**result, "status": "unknown", "liveness": state.get("liveness")}
        logs = []
        for path in sorted((d / "logs").glob("*.log")) if (d / "logs").is_dir() else []:
            logs.append(f"--- {path.name} ---\n{_tail(path, max(500, min(int(tail or 12000), 30000)))}")
        return _cap(json.dumps(result, ensure_ascii=False, indent=2) + "\n" + "\n".join(logs), 40000)
    if action == "stop":
        recovered = _windows_stop(d, settle_stop=True)
        if recovered is not None:
            return recovered
        prior = _read_json(d / "result.json")
        prior_stop = _read_json(d / "stop.json")
        import forge_verify_remote
        request = _read_json(d / 'request.json', {}) or {}
        owning_scope = task.get('scope') or 'self'
        status = forge_verify_remote.result_status(request, prior or {}, scope=owning_scope)
        if (status in forge_verify_remote.MATRIX_TERMINAL
                and not (isinstance(prior_stop, dict) and prior_stop.get("state") in {'pending','unresolved'})):
            _event(task_id, "verification_stopped", verification_id=verification_id,
                   summary=frame_language.text('forge.execution.101', v0=f'{verification_id}'))
            return frame_language.text('forge.execution.102', v0=f'{verification_id}')
        marker = d / "stop-request.json"
        if not marker.is_file():
            _atomic_json(marker, {"requested_at": _now(), "reason": "verify.stop"})
        if prior and status == 'unknown':
            note = frame_language.text('forge.integration.proof')
            _atomic_json(d / 'stop.json', {'state': 'unresolved', 'at': _now(), 'note': note})
            return f'{verification_id}: {note}'
        # The supervisor owns its checks in PRIVATE process groups. Killing
        # only the supervisor's group cannot establish their exit. It reads
        # this marker and writes one terminal result only after child-group
        # readback; a timeout here leaves the marker as a durable unknown.
        forge_verify_remote.stop_owned(sys.modules[__name__], d)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if forge_verify_remote.reconcile_dead_supervisor(sys.modules[__name__], d):
                return f"{verification_id}: {frame_language.text('forge.integration.settled')}"
            refusal = _read_json(d / "stop.json")
            if isinstance(refusal, dict) and refusal.get("state") == "unresolved":
                msg = str(refusal.get("note") or frame_language.text('forge.execution.103'))
                _event(task_id, "verification_stop_failed", verification_id=verification_id,
                       summary=f"{verification_id}: {msg}")
                return frame_language.text('forge.execution.104', v0=f'{verification_id}', v2=f'{msg}')
            completed = _read_json(d / "result.json")
            if forge_verify_remote.result_status(request, completed, scope=owning_scope) in forge_verify_remote.MATRIX_TERMINAL:
                _event(task_id, "verification_stopped", verification_id=verification_id,
                       summary=frame_language.text('forge.execution.105', v0=f'{verification_id}', v2=f"{completed['status']}"))
                return frame_language.text('forge.execution.106', v0=f'{verification_id}', v2=f"{completed['status']}")
            time.sleep(.1)
        msg = frame_language.text('forge.execution.107')
        _event(task_id, "verification_stop_failed", verification_id=verification_id,
               summary=f"{verification_id}: {msg}")
        return frame_language.text('forge.execution.108', v0=f'{verification_id}', v2=f'{msg}')
    return "action: plan | start | poll | stop | list"


@frame_language.pinned
def source_update_task(task_id: str, root: str, plan_id: str, input_sha256: str,
                       worker_script: str, max_active_workers: int = 1) -> dict:
    """Trusted coordinator-only isolated merge registration, never a general worker."""
    if not re.fullmatch(r"code-[0-9a-f]{8}", task_id):
        raise ValueError(frame_language.text('forge.lifecycle.150'))
    if not all(re.fullmatch(r"[0-9a-f]{64}", value or "") for value in (plan_id, input_sha256)):
        raise ValueError(frame_language.text('forge.lifecycle.151'))
    if int(max_active_workers) != 1:
        raise ValueError(frame_language.text('forge.lifecycle.152'))
    source_update_worker = _review_adapter_module('source_update')
    script = Path(worker_script).resolve()
    if script not in (Path(source_update_worker.__file__).resolve(), _typed_review_script()) or not script.is_file():
        raise ValueError(frame_language.text('forge.lifecycle.153'))
    directory = Path(root).resolve()
    if not directory.is_dir():
        raise ValueError(frame_language.text('forge.lifecycle.154'))
    metadata = {"schema": 1, "root": str(directory), "plan_id": plan_id,
                "input_sha256": input_sha256, "worker_script": str(script),
                "runtime_code_dir": str(REPO.resolve())}
    with _mutation_lock(task_id):
        prior = get(task_id)
        if prior:
            if prior.get("source_update") != metadata:
                raise ValueError(frame_language.text('forge.lifecycle.155'))
            return prior
        task = {"id": task_id, "root": str(directory), "source_root": str(directory),
                "goal": frame_language.text('forge.lifecycle.156'), "isolation": "frozen-source-update",
                "status": "active", "priority": "normal", "created": _now(),
                "max_active_workers": 1, "run_context": None, "source_update": metadata}
        _save_task(task)
        return task


@frame_language.pinned
def self_review_task(task_id: str, root: str, subject_sha256: str,
                     worker_script: str, max_active_workers: int = 1) -> dict:
    if not re.fullmatch(r"code-[0-9a-f]{8}", task_id):
        raise ValueError(frame_language.text('forge.lifecycle.157'))
    if not re.fullmatch(r"[0-9a-f]{64}", subject_sha256):
        raise ValueError(frame_language.text('forge.lifecycle.158'))
    script = Path(worker_script).resolve()
    self_review_worker = _review_adapter_module('self_review')
    if script not in (Path(self_review_worker.__file__).resolve(), _typed_review_script()) or not script.is_file():
        raise ValueError(frame_language.text('forge.lifecycle.159'))
    metadata = {"schema": 1, "root": str(Path(root).resolve()),
                "subject_sha256": subject_sha256, "worker_script": str(script), "result_identity": True,
                "runtime_code_dir": str(REPO.resolve())}
    with _mutation_lock(task_id):
        prior = get(task_id)
        if prior:
            if prior.get("self_review") != metadata:
                raise ValueError(frame_language.text('forge.lifecycle.160'))
            return prior
        task = {"id": task_id, "root": metadata["root"], "source_root": metadata["root"],
                "goal": frame_language.text('forge.lifecycle.161'), "isolation": "frozen-code",
                "status": "active", "priority": "normal", "created": _now(),
                "max_active_workers": _worker_slots(max_active_workers),
                "run_context": None, "self_review": metadata}
        _save_task(task)
        return task



def _typed_review_script() -> Path:
    """Only the bundled Forge adapter may consume the coordinator's manifest."""
    return Path(__file__).with_name("forge_review_worker.py").resolve()


def _review_adapter_module(kind: str):
    import importlib
    name = 'source_update_worker' if kind == 'source_update' else 'self_review_worker'
    for prefix in ('localharness.', ''):
        try:
            return importlib.import_module(prefix + name)
        except ModuleNotFoundError as exc:
            if exc.name not in {name, 'localharness', 'localharness.' + name}:
                raise
    return importlib.import_module('forge_review_worker')


@frame_language.pinned
def _worker_script(task: dict) -> Path:
    if task.get("source_update"):
        adapter = _review_adapter_module('source_update')
        metadata = task["source_update"]
    elif task.get("self_review"):
        adapter = _review_adapter_module('self_review')
        metadata = task["self_review"]
    else:
        return REPO / "forge_worker.py"
    script = Path(metadata["worker_script"]).resolve()
    if (script not in (Path(adapter.__file__).resolve(), _typed_review_script()) or not script.is_file()
            or metadata.get("runtime_code_dir") != str(REPO.resolve())
            or metadata.get("root") != str(Path(task["root"]).resolve())):
        raise ValueError(frame_language.text('forge.lifecycle.162'))
    return script


def _snapshot_reviewer_has_no_children(task_id: str, request: dict) -> bool:
    """The bound snapshot adapter can only read files in this process.

    Unlike ordinary reviewers, it cannot execute inspect commands, spawn tools
    or delegate. Its absent supervisor therefore has no untracked child tree.
    Do not extend this exception to source-update workers or ordinary agents.
    """
    task = get(task_id) or {}
    metadata = task.get("self_review")
    if (not isinstance(metadata, dict) or metadata.get("schema") != 1
            or request.get("role") != "reviewer" or request.get("parent_unit_id")
            or request.get("self_review") != metadata or task.get("source_update")):
        return False
    try:
        _worker_script(task)  # checks installed adapter, runtime and frozen root
    except (ValueError, OSError, ImportError, KeyError):
        return False
    return True


@frame_language.pinned
def _agent_capacity(task_id: str, request: dict, *, units: dict | None = None,
                    task: dict | None = None, new_process: bool = True) -> str:
    task = task if task is not None else (get(task_id) or {})
    def rows_of(kind):
        return units[kind] if units is not None else _units(task_id, kind)
    rows = [r for r in rows_of("agents") if r.get("id") != request.get("id")]
    residents = [r for r in rows if r.get("status") in (_LIVE_UNIT_STATES | {"unknown"})
              or (r.get("status") in (_TERMINAL_AGENT_STATES | {"lost"})
                  and not _root_released(task_id, str(r["id"])) and not _writer_ended(
                  _unit_dir(task_id, "agents", str(r["id"]))))]
    configured = task.get('max_active_workers')
    limit = _worker_slots(configured) if configured is not None else None
    if limit is not None and len(residents) >= limit:
        # A waiting parent reserves its slot until the selected child is
        # admitted. Then the child accounts for that same slot, even when
        # considering another branch in the middle of a queue drain.
        resident_ids = {str(row["id"]) for row in residents}
        occupied = sum(not _yielded_to(task_id, unit, str(request["id"]), or_selected_in=resident_ids)
                       for unit in resident_ids)
        if occupied >= limit:
            return frame_language.text('forge.workers.20', v1=occupied, v3=limit)
    if request.get("role") == "worker":
        import forge_roots
        foreign = forge_roots.foreign_writer_reason(sys.modules[__name__], task_id)
        if foreign:
            return foreign
        # The writer lease is still relative to this request, not the slot count.
        writers = [str(r["id"]) for r in residents if r.get("role") == "worker"
                   and not _yielded_to(task_id, str(r["id"]), str(request["id"]))]
        for kind in ("processes", "verifications"):
            writers.extend(str(r["id"]) for r in rows_of(kind)
                           if not r.get('custody_recovered') and r.get("status") not in (_TERMINAL_AGENT_STATES | {
                               "passed", "passed_with_skips", "stale"}))
        if writers:
            return frame_language.text('forge.workers.21') + ",".join(writers)
    if new_process and not (task.get('source_update') or task.get('self_review')):
        import forge_capacity
        return forge_capacity.launch_reason(row for row in residents
            if row.get('status') != 'waiting' or not _writer_ended(_unit_dir(task_id, 'agents', row['id'])))
    return ''


def _yielded_to(task_id: str, parent: str, child: str, *, or_selected_in: set[str] | None = None) -> bool:
    handoff = _read_json(_unit_dir(task_id, "agents", parent) / "handoff.json", {}) or {}
    if handoff.get('state') != 'waiting' and child:
        plan = forge_swarm.load(_task_dir(task_id))
        participants = {n.get('agent_id'): n for n in plan.get('nodes', [])}
        parked = participants.get(parent, {}).get('mesh_wait')
        if parked and parked.get('agent_id') == parent:
            seen = set()
            while child and child not in seen:
                if child in participants:
                    return child != parent and not participants[child].get('mesh_cancel')
                seen.add(child)
                child = _parent_of(task_id, child)
            return False
    selected = str(handoff.get("child_unit_id") or "")
    return (handoff.get("state") == "waiting" and bool(selected)
            and _parent_of(task_id, selected) == parent
            and ((or_selected_in is not None and selected in or_selected_in)
                 or _in_subtree(task_id, selected, child)))


def release_worker_root(request_path: str | Path) -> None:
    """Worker finalization relinquishes root tools, not its private journal or OS process.

    A terminal file by itself is not a handoff. This is emitted only after the
    actual worker loop has ended; every later tool admission is terminal-fenced.
    Detached jobs retain independent custody and may still forbid a transfer.
    """
    path = Path(request_path).resolve()
    request = _read_json(path, {}) or {}
    tid = str(request.get("task_id") or "")
    with _mutation_lock(tid):
        unit, _ = _worker_parent(tid, str(path))
        result = _read_json(path.parent / "result.json", {}) or {}
        if result.get("status") in _TERMINAL_AGENT_STATES:
            _atomic_json(path.parent / "root-released.json", {"unit_id": unit,
                "result_sha256": _result_identity(path.parent / "result.json"), "at": _now()})


def _root_released(task_id: str, unit_id: str) -> bool:
    return _release_matches(_unit_dir(task_id, 'agents', unit_id))


def _release_matches(directory: Path, *, failed_start=False) -> bool:
    release = _read_json(directory / "root-released.json", {}) or {}
    if not isinstance(release, dict) or release.get('unit_id') != directory.name:
        return False
    if failed_start or 'failed_start_for' in release:
        revision = _result_identity(directory / 'request.json')
        if not revision or release.get('failed_start_for') != revision:
            return False
    digest = _result_identity(directory / "result.json")
    return bool(digest) and release.get('result_sha256') == digest


@frame_language.pinned
def _detached_writer_reason(task_id: str) -> str:
    settled = _TERMINAL_AGENT_STATES | {"passed", "passed_with_skips", "stale"}
    outstanding = [str(row["id"]) for kind in ("processes", "verifications")
                   for row in _units(task_id, kind) if not row.get('custody_recovered') and row.get("status") not in settled]
    return frame_language.text('forge.workers.22') + ",".join(outstanding) if outstanding else ""


def _wait_answer(child, status, reason, **fields):
    return json.dumps({"status": status, "reason": reason, "agent_id": child, **fields},
                      ensure_ascii=False)


def _fill_result_preview(view, result, render, budget):
    """Poll and wait keep the answer whole or absent, counting the escaped envelope."""
    if isinstance(result.get("result"), str):
        view["result_chars"] = len(result["result"])
    for key in ("result", "complete", "stop_reason", "error", "unread_child_answers", "stop", "tool_calls", "tool_errors", "finished"):
        if isinstance(result.get(key), str) and len(result[key]) > budget:
            continue
        if key in result and len(render({**view, key: result[key]})) <= budget:
            view[key] = result[key]


def _released_wait_answer(child, reason, digest, result, *, paged, blocked, missing=False):
    # A parent's trace stores the entire serialized tool answer. Never nest
    # another trace in it. Reconstruct the same bytes after a crash: no logs,
    # progress, wall clock or other mutable observations in this projection.
    status, fields = "settled", {}
    if missing:
        status = 'blocked'
        fields.update(observation='missing_result', blocked_descendant=blocked)
        reason = frame_language.text('forge.delegate.lost_descendant', reason=reason)
    elif blocked:
        status = "blocked"
        fields.update(observation="nonterminal", blocked_descendant=blocked)
        reason = frame_language.text('forge.delegate.queued_descendant', reason=reason)

    if paged:
        def render(preview):
            return _wait_answer(child, status, reason, result_sha256=digest, result=preview,
                                view_truncated=True, detail=frame_language.text('forge.delegate.detail'), **fields)

        view = {"status": result["status"]}
        _fill_result_preview(view, result, render, 12_000)
        if not result.items() <= view.items():
            return render(view)
    # Legacy parents have no page reader. Retain their exact journal format.
    return _wait_answer(child, status, reason, result_sha256=digest, result=result, **fields)


def _queued_checkpoint_resume(directory, row, previous, original):
    """An ordinary pending Resume is an admission receipt, not a launch."""
    import forge_runtime
    source = row.get('continuation_source')
    if not isinstance(source, dict) or not (directory / 'resume.json').is_file():
        return False
    try:
        origin = Path(source['unit_dir']).resolve()
        if origin.parent != directory.parent.resolve() or origin == directory.resolve():
            return False
        if origin != previous.resolve() and (original.get('continuation_source') != source
                                             or not _writer_ended(origin)):
            return False
        receipt = forge_runtime.unstarted_continuation(directory, source)
        info = forge_runtime.continuation_info(origin, allow_torn_tail=True)
        return (info['safe'] and bool(info['generation']) and all(receipt.get(k) is True for k in
                ('authorized', 'old_writer_ended', 'task_control_permits'))
                and all(receipt.get(k) == source.get(k) == info[k]
                        for k in ('generation', 'checkpoint_sha256', 'journal')))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        return False


def _unstarted_descendant(task_id, unit, directory):
    # The task mutex excludes launch publication. Never infer absence of an
    # owner from a queued *projection* alone (e.g. an interrupted restart).
    row = _read_json(directory / "request.json", {}) or {}
    if (row.get('status') != 'queued' or row.get('id') != unit or row.get('task_id') != task_id
            or any(row.get(k) for k in ('supervisor_pid', 'supervisor_started_at', 'process_identity',
                                        'wait_launch_id'))
            or any((directory / name).exists() for name in ('result.json', 'checkpoint.json', 'events.jsonl',
                        'stop.json', 'progress.json', 'handoff.json', 'writer.lock', 'windows-job.json'))
            or ((directory / 'supervisor.log').exists() and row.get('supervisor_publication_required') is not True)
            or any(directory.glob('resume-consumed-*.json'))):
        return False
    continuation = 'continuation_source' in row or (directory / 'resume.json').exists()
    previous = row.get('resume_of')
    if not previous:
        return not continuation
    if (not isinstance(previous, str) or not re.fullmatch(r'agent-[A-Za-z0-9_.-]+', previous)
            or previous != row.get('previous_unit_id') or previous == unit):
        return False
    source = directory.parent / previous
    original = _read_json(source / 'request.json', {}) or {}
    digest = _result_identity(source / 'result.json')
    if (original.get('id') != previous
            or any(original.get(k) != row.get(k) for k in ('task_id', 'parent_unit_id', 'role', 'root'))):
        return False
    result = _read_json(source / 'result.json', {}) or {}
    stop = _read_json(source / 'stop.json', {}) or {}
    expected = row.get('previous_result_sha256')
    if continuation:
        # A writer may have exited at a safe checkpoint without publishing a
        # result. Only a settled Stop may add one after Resume (as for swarm).
        if (digest != expected and not (expected == '' and digest and result.get('status') == 'stopped'
                and stop.get('state') == 'settled' and stop.get('result_sha256') == digest)):
            return False
        return (result.get('status') != 'done' and _writer_ended(source)
                and _queued_checkpoint_resume(directory, row, source, original))
    # A cancelled queue entry without a checkpoint needs its exact Stop.
    if not digest or digest != expected:
        return False
    return (result.get('status') == 'stopped' and result.get('never_started') is True
            and original.get('status') == 'queued' and not original.get('supervisor_pid')
            and stop.get('state') == 'settled' and stop.get('result_sha256') == digest)


def _lost_wait_writer_exited(directory: Path, state: dict) -> bool:
    # A verified reboot witness preserves historical, unresolved Stop files.
    # Otherwise Stop owns settlement, and an unreadable result is not absent.
    return (state.get('status') == 'lost' and _writer_ended(directory)
            and not (directory / 'result.json').exists()
            and (state.get('custody_recovered') is True or not (directory / 'stop.json').exists()))


def _child_wait_result(task_id: str, child: str, target: Path, *, request: dict, handoff: dict) -> tuple[str, dict] | None:
    """Under the task mutex, return nonempty evidence only when custody can return."""
    state = _unit_state(target)
    status = state.get('status')
    loss_pinned = 'lost_child_request_sha256' in handoff
    if status in {"lost", "unknown"}:
        # A selected Stop fences the branch under the mutex, then does its
        # process work outside it. This observation is not the Stop outcome.
        if (not state.get('custody_recovered') and
                (_read_json(target / 'stop.json', {}) or {}).get('state') in {'pending', 'settled'}):
            return None
        if not _lost_wait_writer_exited(target, state) or 'result_sha256' in handoff:
            return _wait_answer(child, "unknown", frame_language.text('forge.workers.24'),
                                execution_status=status, liveness=state.get("liveness")), {}
    else:
        if status not in _TERMINAL_AGENT_STATES:
            return None
        try:
            raw = (target / "result.json").read_bytes()
            result = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(result, dict) or result.get("status") not in _TERMINAL_AGENT_STATES:
            return None
        digest = hashlib.sha256(raw).hexdigest()
        if loss_pinned:
            # Only a settled Stop may add its own result after observed loss.
            stop = _read_json(target / 'stop.json', {}) or {}
            if (result['status'] != 'stopped' or stop.get('state') != 'settled'
                    or stop.get('result_sha256') != digest or not _writer_ended(target)):
                return None
        elif not (_root_released(task_id, child) or _writer_ended(target)):
            return None
    # Release can precede physical exit, but no child or descendant may still
    # own the shared root. Detached jobs retain their separate custody.
    # A reader never owned the writer lease. A job of a concurrent writer
    # neither blocks its slot return nor becomes a job of the waiting reader.
    reason = _detached_writer_reason(task_id) if request.get('role') == 'worker' else ''
    if reason:
        return _wait_answer(child, "unknown", frame_language.text('forge.delegate.yielded', reason=reason)), {}
    blocked = handoff.get("blocked_descendant")
    missing = handoff.get('missing_result', False)
    lost = set()
    for row in _units(task_id, "agents"):
        unit = str(row["id"])
        if unit == child or not _in_subtree(task_id, child, unit):
            continue
        directory = _unit_dir(task_id, "agents", unit)
        if row.get("status") == "queued" and _unstarted_descendant(task_id, unit, directory):
            # Admission is fenced by this terminal child. No process owns a
            # slot; give the parent a decision, not a spin or implicit Stop.
            blocked = blocked or unit
        elif _lost_wait_writer_exited(directory, row):
            lost.add(unit)
        elif (row.get("status") not in _TERMINAL_AGENT_STATES
              or not (_root_released(task_id, unit) or _writer_ended(directory))):
            return None
    # All writers are accounted for. A successor might have stopped before
    # this first observation. Return the slot, never invent the lost result.
    if not blocked and lost:
        blocked = min(lost)
        missing = True
    if status == 'lost' or loss_pinned:
        # Pin the physical assignment (including its published process), not a
        # synthetic result. Later Stop must not rewrite this historical answer.
        revision = _result_identity(target / 'request.json')
        if (not revision or handoff.get('lost_child_request_sha256', revision) != revision
                or 'result_sha256' in handoff or (loss_pinned and not handoff.get('blocked_descendant'))):
            return None
        evidence = {'lost_child_request_sha256': revision}
        if not loss_pinned:
            handoff.update(evidence, blocked_descendant=blocked or child)
            _save_worker_handoff(_unit_dir(task_id, 'agents', request['id']), handoff)
        return _wait_answer(child, 'blocked', frame_language.text('forge.delegate.lost_child'),
                            observation='missing_result', blocked_descendant=handoff['blocked_descendant']), evidence
    if handoff.get("result_sha256", digest) != digest:
        return None
    if blocked and not handoff.get("blocked_descendant"):
        # Pin the observation before either writer can append a tool result.
        # A later explicit Stop must not change reconstructed journal bytes.
        handoff.update(blocked_descendant=blocked, result_sha256=digest)
        if missing:
            handoff['missing_result'] = True
        _save_worker_handoff(_unit_dir(task_id, "agents", request["id"]), handoff)
    released_what = frame_language.text('forge.workers.25' if state.get('role') == 'worker'
                                        else 'forge.delegate.reader')
    answer = _released_wait_answer(child, released_what, digest, result,
                                   paged=delegate_pages_enabled(request), blocked=blocked, missing=missing)
    return answer, {'result_sha256': digest}


def _save_worker_handoff(directory: Path, handoff: dict) -> None:
    if handoff.get("wait"):
        import forge_runtime
        forge_runtime.atomic_json(directory / "handoff.json", handoff)
    else:
        _atomic_json(directory / "handoff.json", handoff)


def _durable_wait_eligible(task: dict) -> bool:
    return ((sys.platform.startswith("linux") or sys.platform in {"darwin", "win32"})
            and task.get("scope") in {None, "self", "local"} and not task.get("device_id")
            and not _dedicated_adapter(task))


def _bound_child_wait(directory: Path, request: dict):
    import forge_runtime
    handoff = _read_json(directory / "handoff.json", {}) or {}
    if (not isinstance(handoff, dict) or not isinstance(handoff.get("wait"), dict)
            or handoff.get("state") not in {"waiting", "returned"}):
        return None
    if not _durable_wait_eligible(get(directory.parent.parent.name) or {}):
        return None
    child = handoff.get("child_unit_id")
    if not isinstance(child, str) or not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", child):
        return None
    proof = forge_runtime.wait_checkpoint(directory, request, child)
    return (handoff, *proof) if proof and proof[1] == handoff["wait"] else None


def _immediate_delegate_child(task_id: str, parent: str, child: str, request: dict) -> bool:
    row = _read_json(_unit_dir(task_id, "agents", child) / "request.json", {}) or {}
    return (bool(parent) and child != parent and request.get('role') in {'worker', 'scout', 'reviewer'}
            and (row.get('role') in {'scout', 'reviewer'}
                 or row.get('role') == request.get('role') == 'worker')
            and row.get("task_id") == task_id
            and row.get("id") == child and row.get("root") == request.get("root")
            and _parent_of(task_id, child) == parent)


@frame_language.pinned
def _wait_worker_child(task_id: str, parent_path: str, child: str, *, durable: bool = False) -> str:
    """Lend one active slot to one branch; only a journal-bound wait survives exit."""
    parent, request = _worker_parent(task_id, parent_path)
    directory = _unit_dir(task_id, "agents", parent)
    target = _unit_dir(task_id, "agents", child)
    with _mutation_lock(task_id):
        reason = _admission_reason(task_id, parent_path)
        if reason:
            return _wait_answer(child, "refused", reason)
        if not _immediate_delegate_child(task_id, parent, child, request):
            return _wait_answer(child, "refused", frame_language.text('forge.workers.23'))
        writer = request.get('role') == 'worker'
        reason = _detached_writer_reason(task_id) if writer else ''
        if reason:
            return _wait_answer(child, "refused", reason)
        handoff = {"state": "waiting", "child_unit_id": child, "at": _now()}
        if durable and _durable_wait_eligible(get(task_id) or {}):
            import forge_runtime
            proof = forge_runtime.wait_checkpoint(directory, request, child)
            if not proof:
                return _wait_answer(child, 'refused', frame_language.text('forge.delegate.checkpoint'))
            handoff["wait"] = proof[1]
        _save_worker_handoff(directory, handoff)
        _event(task_id, "worker_yielded", agent_id=parent, child_unit_id=child)
    while True:
        with _mutation_lock(task_id):
            reason = _admission_reason(task_id, parent_path, waiting=True)
            if reason:
                return _wait_answer(child, "refused", reason)
            observed = _child_wait_result(task_id, child, target, request=request, handoff=handoff)
            # A worker cannot consume even a diagnostic while yielded: the
            # next control check would stop the parent and seal the journal.
            # Keep observing the SAME intent until settled or parent control.
            if durable and observed is not None and not observed[1]:
                observed = None
            if observed is None:
                # The waiting parent may itself be preventing this fork. Only
                # take the root back from a child that has never been launched.
                import forge_capacity
                queued = _read_json(target / 'request.json', {}) or {}
                if (str(queued.get('queued_reason')).startswith(forge_capacity.PRESSURE)
                        and _unstarted_descendant(task_id, child, target)
                        and _immediate_delegate_child(task_id, parent, child, request)
                        and _read_json(directory / 'handoff.json') == handoff):
                    # Preserve the nonterminal observation as of this handoff.
                    # The next queue drain may replace the pressure reason.
                    _save_worker_handoff(directory, {**handoff, 'state': 'returned',
                        'withdrawn_reason': queued['queued_reason'], 'at': _now()})
                    _event(task_id, 'worker_wait_withdrawn', agent_id=parent, child_unit_id=child)
                    return _wait_answer(child, 'queued', queued['queued_reason'], observation='nonterminal')
            if observed is not None:
                output, evidence = observed
                if evidence:
                    _save_worker_handoff(directory, {**handoff, **evidence, "state": "returned", "at": _now()})
                    _event(task_id, "worker_reacquired", agent_id=parent, child_unit_id=child)
                return output
        tick_queued(task_id)
        time.sleep(.1)


def _resume_child_wait(task_id: str, directory: Path, request: dict, beat) -> int | None:
    """Retry interrupted launches, never an admitted replacement's explicit refusal."""
    import forge_runtime
    if any((directory / name).exists() for name in ('result.json', 'stop.json', 'stop-request.json',
                                                    'custody-recovery.json', 'custody-reboot-witness.json')):
        return None
    bound = _bound_child_wait(directory, request)
    if not bound:
        return None
    handoff, state, binding = bound
    retire = None
    if os.name == 'nt' and (request.get('supervisor_publication_required')
                            or (directory / 'windows-job.json').exists()):
        # A Windows Job is already bound *before* PID publication. A crash
        # at that point may have left an executing tree, not a vacant slot.
        import forge_windows_custody as custody
        if (directory / custody.BINDING).exists() or request.get('supervisor_pid'):
            retire = custody.wait_exit(directory)
            if not retire:
                return None
            handoff['retired_job'] = retire
    launch_id = ""
    if handoff.get("restart_requested"):
        launch_id = str(handoff.get("wait_launch_id") or "")
        unpublished = (request.get("wait_launch_id") == launch_id
                       and request.get("status") == "starting"
                       and not request.get("supervisor_pid") and not request.get("process_identity"))
        if not launch_id or (not unpublished and not retire and not _writer_ended(directory)):
            return None
        # Read after exit: the admitted owner can record refusal just before
        # dying. Neither an unpublished launch nor a crash writes this marker.
        refused = forge_runtime._read(directory / 'wait-restart-refused.json', {})
        if not isinstance(refused, dict) or refused.get('wait_launch_id') == launch_id:
            return None
        if not unpublished and request.get("wait_launch_id") == launch_id:
            receipt = forge_runtime._read(directory / "resume.json", {}) or {}
            if (receipt.get("wait_launch_id") != launch_id or receipt.get("authorized") is not True
                    or any(receipt.get(key) != value for key, value in binding.items())):
                return None
            # The prior replacement owned this launch but exited before
            # consuming the exact wait receipt and publishing a checkpoint.
            launch_id = ""
    elif not retire and not _writer_ended(directory):
        return None
    parent = directory.name
    child = handoff["child_unit_id"]
    if (_admission_reason(task_id, str(directory / "request.json"), waiting=True)
            or not _immediate_delegate_child(task_id, parent, child, request)):
        return None
    if 'withdrawn_reason' in handoff:
        import forge_capacity
        reason = handoff['withdrawn_reason']
        if (handoff.get('state') != 'returned' or not isinstance(reason, str)
                or not reason.startswith(forge_capacity.PRESSURE)
                or 'result_sha256' in handoff or 'lost_child_request_sha256' in handoff):
            return None
        observed = (_wait_answer(child, 'queued', reason, observation='nonterminal'),
                    {'withdrawn_reason': reason})
    else:
        # A settings change cannot translate an already-journaled tool response.
        with frame_language.use(state.get('frame_language', 'en')):
            observed = _child_wait_result(task_id, child, _unit_dir(task_id, "agents", child),
                                          request=request, handoff=handoff)
    if observed is None:
        return None
    output, evidence = observed
    if not evidence or _agent_capacity(task_id, request):
        return None
    # The writer lock orders append/recovery with any old journal owner. It
    # never blocks under the task mutex. An existing exact append is reusable.
    journal = forge_runtime.Journal(directory)
    try:
        forge_runtime.restore_unconsumed_wait_checkpoint(directory, binding)
        event_identity = forge_runtime.settle_wait(journal, state, binding, output, child,
            child_lost='lost_child_request_sha256' in evidence, withdrawn='withdrawn_reason' in evidence)
        if not event_identity:
            return None
        launch_id = launch_id or uuid.uuid4().hex
        subject = ({'child_result_sha256': evidence['result_sha256']}
                   if 'result_sha256' in evidence else evidence)
        # Reserve the new id first. If interrupted before resume.json, the
        # request still names the previous launch; the next tick can safely
        # reconstruct this unpublished reservation under the same mutex.
        _save_worker_handoff(directory, {**handoff, **evidence, "state": "returned",
            "restart_requested": True, "wait_launch_id": launch_id, "old_pid": request.get("supervisor_pid"),
            "old_birth": request.get("supervisor_started_at"), "at": _now()})
        forge_runtime.atomic_json(directory / "resume.json", {**binding,
            "wait_event_sha256": event_identity, "wait_launch_id": launch_id,
            "child_unit_id": child, **subject,
            "authorized": True, "old_writer_ended": True, "task_control_permits": True})
    finally:
        journal.close()
    if retire:
        custody.retire_wait_job(directory, retire)
    next_request = {key: value for key, value in request.items()
                    if key not in {"supervisor_pid", "supervisor_started_at", "process_identity"}}
    next_request["wait_launch_id"] = launch_id
    try:
        pid = _launch_agent_unlocked(task_id, directory, next_request, beat)
    except _RunnerStartedBeforeError as exc:
        _event(task_id, "worker_wait_launch_unconfirmed", agent_id=parent,
               child_unit_id=child, wait_launch_id=launch_id, pid=exc.pid)
        return None
    _event(task_id, "worker_wait_restarted", agent_id=parent, child_unit_id=child,
           prior_generation=binding["generation"], **evidence)
    return pid


def _launch_agent_unlocked(task_id: str, directory: Path, request: dict, beat, *,
                           report_inline: bool = False) -> int:
    task = get(task_id) or {}
    script = _worker_script(task)
    request.pop('queued_for_memory', None)
    request.update(status="starting", queued_reason="", supervisor_publication_required=True)
    _atomic_json(directory / "request.json", request)
    try:
        beat(lease_sec=20)
        pid = _spawn_runner(script, directory / "request.json", directory / "supervisor.log")
    except Exception as exc:
        if isinstance(exc, _RunnerStartedBeforeError):
            if request.get("wait_launch_id") or (directory / "windows-job.json").exists():
                # The child exists but this attempt has not been admitted. Keep
                # the durable claim; the worker can only record its refusal.
                raise
            pid = exc.pid  # Ordinary workers keep their established live ownership.
        else:
            # Only this path knows no child could have been admitted. Bind
            # that fact to the exact starting request and terminal error. A
            # missing PID, a generic error, or a later publication failure
            # alone never suffices. Publish result.json LAST as commit point.
            import forge_runtime
            failure = {"status": "error", "finished": _now(),
                       "error": f"{type(exc).__name__}: {exc}", "reported_inline": report_inline}
            revision = _result_identity(directory / 'request.json')
            if (revision and not (directory / 'windows-job.json').exists()
                    and isinstance(exc, (OSError, ValueError, subprocess.SubprocessError))):
                _atomic_json(directory / 'root-released.json', {
                    'unit_id': request['id'], 'at': _now(), 'failed_start_for': revision,
                    'result_sha256': hashlib.sha256(forge_runtime._json_bytes(failure)).hexdigest()})
            forge_runtime.atomic_json(directory / 'result.json', failure)
            emit_unit_event(task_id, request["id"], failure, request=request)
            raise
    try:
        request.update(supervisor_pid=pid, supervisor_started_at=_proc_started_at(pid), status="running")
        import forge_liveness
        request['process_identity'] = forge_liveness.capture(pid)
        _atomic_json(directory / "request.json", request)
    except Exception as exc:
        raise _RunnerStartedBeforeError(pid, exc) from exc
    try:
        forge_liveness.observe(directory, request, _atomic_json)
    except OSError as exc:
        if not request.get("wait_launch_id"):
            raise _RunnerStartedBeforeError(pid, exc) from exc
        # Observation can be refreshed; publication of ownership already succeeded.
    return pid



_QUEUE_OBSERVER: dict = {}
_QUEUE_OBSERVER_LOCK = threading.Lock()
_QUEUE_COLD_BATCH = 16


def _directory_identity(path: Path):
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def _queued_identities() -> list[Path]:
    """A disposable discovery hint, never queue authority.

    Spawn/Resume always publish a NEW unit directory. Watch those directory
    identities (also cross-process), not every retained request twice a second.
    A directory observed before request publication stays unread/current until
    published. Restart rebuilds in bounded batches; queued units are re-read and
    admitted only under the task mutex. No new durable index is needed.
    """
    import forge_liveness

    with _QUEUE_OBSERVER_LOCK:
        root = str(TASKS_DIR.resolve())
        state = _QUEUE_OBSERVER
        if state.get("root") != root:
            state.clear()
            state.update(root=root, stamp=None, tasks={}, scans=deque(), unread=deque(), queued=set(), current={})
        stamp = _directory_identity(TASKS_DIR)
        if stamp != state["stamp"]:
            # Capture BEFORE enumeration: a producer racing this pass causes
            # another discovery pass, rather than being stamped as already read.
            state["stamp"] = stamp
            for directory in TASKS_DIR.iterdir() if stamp is not None else ():
                if directory.is_dir() and directory.name not in state["tasks"]:
                    state["tasks"][directory.name] = {"stamp": None, "seen": set()}
        for tid, observed in state["tasks"].items():
            agents = _task_dir(tid) / "agents"
            signature = _directory_identity(agents)
            if signature != observed["stamp"]:
                observed["stamp"] = signature
                if not observed.get("scanning"):
                    observed["scanning"] = True
                    state["scans"].append(tid)
        for _ in range(min(_QUEUE_COLD_BATCH, len(state["scans"]))):
            tid = state["scans"].popleft()
            observed = state["tasks"][tid]
            observed["scanning"] = False
            for directory in (_task_dir(tid) / "agents").glob("agent-*"):
                if directory.name not in observed["seen"]:
                    observed["seen"].add(directory.name)
                    state["unread"].append(directory)
        # Incomplete publications rotate behind other discoveries, never spin
        # within a tick or consume an unbounded JSON budget.
        candidates = [state["unread"].popleft()
                      for _ in range(min(_QUEUE_COLD_BATCH, len(state["unread"])))]
        for directory in candidates:
            request = _read_json(directory / "request.json")
            if not isinstance(request, dict):
                if directory.is_dir():
                    state["unread"].append(directory)
            else:
                terminal = forge_liveness.has_terminal_result(directory)
                # Reuse bounded admission discovery for current liveness; never
                # scan/read the complete settled history a second time per tick.
                if not terminal:
                    state["current"][directory] = request
                if (request.get("status") in {"queued", "starting"}
                        and (not terminal or request.get("resume_of") and request.get("node_id"))):
                    state["queued"].add(directory)
        return sorted(state["queued"])


@frame_language.pinned
def _queued_dependency_reason(request: dict, by_id: dict) -> str:
    nid = str(request.get("node_id") or "")
    if not nid or request.get("parent_unit_id"):
        return ""
    node = by_id.get(nid)
    if not node or node.get("mesh_cancel") or node.get("agent_id") != request.get("id"):
        return frame_language.text('forge.workers.27')
    return forge_swarm.dependency_reason(node, by_id)


def _recover_swarm_transfers(task_id: str) -> None:
    """Before changing attempt ownership, close any interrupted Resume publication.

    Only on explicit cancellation/rework under the mutation lock, never every poll.
    """
    folder = _task_dir(task_id)
    plan = forge_swarm.load(folder)
    if not plan:
        return
    rows = [_read_json(p, {}) or {} for p in (folder / 'agents').glob('agent-*/request.json')]
    pending = [row for row in rows if row.get('resume_of') and row.get('node_id')]
    changed = False
    while pending:
        for row in pending:
            if _reconcile_swarm_resume(task_id, plan, row):
                pending.remove(row)
                changed = True
                break
        else:
            break
    if changed:
        forge_swarm.save(folder, plan)


def _reconcile_swarm_resume(task_id: str, plan: dict, resumed: dict) -> bool:
    """Finish the reservation transfer for an already published Resume request."""
    previous = resumed.get("previous_unit_id")
    unit = resumed.get("id")
    if (any(not isinstance(key, str) or not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", key)
            for key in (previous, unit)) or resumed.get("resume_of") != previous or unit == previous
            or resumed.get("task_id") != task_id or resumed.get("parent_unit_id")
            or not resumed.get("node_id")):
        return False
    node = next((row for row in plan.get("nodes", []) if row["id"] == resumed["node_id"]), None)
    if (not node or node.get('mesh_cancel') or node.get("agent_id") != previous
            or node.get("reserved_agent_id") not in (None, "", previous, unit)):
        return False  # already committed, or a different attempt owns the node
    predecessor = _unit_dir(task_id, "agents", previous)
    original = _read_json(predecessor / "request.json", {}) or {}
    result_path = predecessor / "result.json"
    result = _read_json(result_path, {}) or {}
    actual_digest = _result_identity(result_path)
    expected_digest = resumed.get("previous_result_sha256")
    stop = _read_json(predecessor / "stop.json", {}) or {}
    # Stop can add its terminal note to an already extinct predecessor after
    # Resume published the successor. The immutable continuation source survives.
    stop_added_result = (expected_digest == "" and bool(actual_digest)
                         and result.get("status") == "stopped" and stop.get("state") == "settled"
                         and stop.get("result_sha256") == actual_digest)
    if (original.get("id") != previous or (original.get("task_id") != task_id)
            or any(resumed.get(k) != original.get(k) for k in ("node_id", "parent_unit_id", "role", "root"))
            or (expected_digest != actual_digest and not stop_added_result)
            or result.get("status") == "done"):
        return False
    node.setdefault("attempts", []).append({k: v for k, v in node.items() if k != "attempts"})
    node.pop('mesh_wait', None)
    node.update(agent_id=unit, reserved_agent_id="", status="queued", previous_unit_id=previous,
                accepted_sha256="", result_sha256="", acceptance="pending")
    return True


def observe_liveness() -> None:
    """Publish dated process facts; no admission/control or model invocation."""
    import forge_liveness
    with _QUEUE_OBSERVER_LOCK:
        current = dict(_QUEUE_OBSERVER.get("current", {}))
    retired = forge_liveness.refresh(TASKS_DIR, _atomic_json, current)
    with _QUEUE_OBSERVER_LOCK:
        for directory in retired:
            _QUEUE_OBSERVER.get("current", {}).pop(directory, None)


def _queue_request(request, reason):
    import forge_capacity
    request.update(status='queued', queued_reason=reason,
                   queued_for_memory=reason.startswith(forge_capacity.PRESSURE))


@frame_language.pinned
def tick_queued(task_id: str = "") -> list[dict]:
    """Drain queued identities and reconcile exact child waits; no blind replay."""
    discovered = _queued_identities()
    observe_liveness()
    if task_id:
        directories = sorted((_task_dir(task_id) / "agents").glob("agent-*"))
    else:
        with _QUEUE_OBSERVER_LOCK:
            current = tuple(_QUEUE_OBSERVER.get("current", ()))
        waiting = {directory for directory in current if (directory / "handoff.json").is_file()}
        directories = sorted(set(discovered) | waiting)
    by_task: dict[str, list[Path]] = {}
    for directory in directories:
        by_task.setdefault(directory.parent.parent.name, []).append(directory)
    outcomes, discharged = [], set()
    for tid, pending in by_task.items():
        try:
            with _mutation_lock(tid, timeout=.1) as beat:
                requests = []
                published_successors = []
                for directory in pending:
                    request = _read_json(directory / "request.json", {}) or {}
                    if request.get("resume_of") and request.get("node_id"):
                        published_successors.append(request)
                    if _unpublished_agent(directory, request) and not (directory / "stop.json").exists():
                        # The coordinator lock was acquired after the previous publisher
                        # exited. Without a PID publication, no spawned process could act.
                        request.update(status="queued", queued_reason="retrying interrupted launch publication")
                        _atomic_json(directory / "request.json", request)
                    if request.get("status") == "queued" and not (directory / "result.json").exists():
                        requests.append((directory, request))
                    else:
                        discharged.add(directory)
                        if (directory / "handoff.json").is_file():
                            try:
                                pid = _resume_child_wait(tid, directory, request, beat)
                            except ValueError as exc:
                                # Hold this damaged journal, not every independent
                                # queued unit. Never mark the damaged wait settled.
                                outcomes.append(dict(task_id=tid, agent_id=directory.name,
                                                     status='unknown', reason=str(exc)))
                                continue
                            if pid is not None:
                                outcomes.append({"task_id": tid, "agent_id": request["id"],
                                                 "pid": pid, "resumed_wait": True})
                if published_successors:
                    plan = forge_swarm.load(_task_dir(tid))
                    changed = [_reconcile_swarm_resume(tid, plan, request) for request in published_successors]
                    if any(changed):
                        forge_swarm.save(_task_dir(tid), plan)
                if not requests:
                    continue
                # A single coherent effective graph per drain. Dispositions and
                # rework use this mutex too; no stale pre-lock snapshot can admit B.
                task = get(tid) or {}
                units = {kind: _units(tid, kind) for kind in ("agents", "processes", "verifications")}
                states = {row["id"]: row for row in units["agents"]}
                snapshots = {}
                def snapshot(aid):
                    if aid not in snapshots:
                        snapshots[aid] = _agent_snapshot(tid, aid, states.get(aid, {"status": "lost"}))
                    return snapshots[aid]
                plan = forge_swarm.refresh(_task_dir(tid), snapshot)
                nodes = {node["id"]: node for node in plan.get("nodes", [])}
                executing = forge_swarm.occupied(plan, queued=False)
                for directory, request in requests:
                    reason = _admission_reason(tid, str(directory / "request.json"))
                    if (directory / "stop.json").exists():
                        reason = frame_language.text('forge.workers.28')
                    reason = reason or _queued_dependency_reason(request, nodes)
                    member = request.get('node_id') and not request.get('parent_unit_id')
                    if not reason and member and forge_swarm.full(plan, executing):
                        reason = frame_language.text('mesh.full')
                    reason = reason or _agent_capacity(tid, request, units=units, task=task)
                    if reason:
                        if request.get("queued_reason") != reason:
                            _queue_request(request, reason)
                            _atomic_json(directory / "request.json", request)
                        continue
                    pid = _launch_agent_unlocked(tid, directory, request, beat)
                    if member:
                        executing += 1
                    # Reserve the newly occupied slot/root for later queued
                    # entries in this same snapshot, without rescanning history.
                    units["agents"] = [request if row["id"] == request["id"] else row
                                       for row in units["agents"]]
                    discharged.add(directory)
                    outcomes.append({"task_id": tid, "agent_id": request["id"], "pid": pid})
                    _event(tid, "agent_dequeued", agent_id=request["id"], summary=f"{request['id']} pid={pid}")
        except _RunnerStartedBeforeError as exc:
            outcomes.append({'task_id': tid, 'status': 'unknown', 'pid': exc.pid, 'reason': str(exc)})
        except (TimeoutError, ValueError, OSError, ImportError, subprocess.SubprocessError) as exc:
            outcomes.append({"task_id": tid, "status": "not_started", "reason": str(exc)})
    with _QUEUE_OBSERVER_LOCK:
        _QUEUE_OBSERVER.get("queued", set()).difference_update(discharged)
        mesh_tasks = tuple(_QUEUE_OBSERVER.get('tasks', ())) if not task_id else ()
    for tid in mesh_tasks:
        if (_task_dir(tid) / 'mesh.pending').is_file():
            try:
                forge_mesh_runtime.pump(sys.modules[__name__], tid)
            except (TimeoutError, OSError, ValueError) as exc:
                outcomes.append({'task_id': tid, 'status': 'mesh_pending', 'reason': str(exc)})
    return outcomes


def _failed_agent_start(directory: Path, request: dict) -> bool:
    if (directory.parent.name != 'agents' or request.get('status') != 'starting'
            or (directory / 'windows-job.json').exists()
            or request.get('supervisor_publication_required') is not True
            or request.get('id') != directory.name or request.get('task_id') != directory.parent.parent.name
            or any(request.get(k) for k in ('supervisor_pid', 'supervisor_started_at', 'process_identity'))):
        return False
    return _release_matches(directory, failed_start=True)


def _wait_stopped_before_launch(directory: Path, request: dict) -> bool:
    """Stop between reserving a wait-restart and publishing its runner."""
    if not (directory / 'handoff.json').is_file() or (directory / 'windows-job.json').exists():
        return False
    bound = _bound_child_wait(directory, request)
    if not bound or bound[0].get('restart_requested') is not True:
        return False
    if (request.get('wait_launch_id') and request['wait_launch_id'] == bound[0].get('wait_launch_id')
            and request.get('status') == 'starting' and request.get('supervisor_publication_required')
            and not any(request.get(k) for k in ('supervisor_pid', 'supervisor_started_at', 'process_identity'))):
        # _admit_wait_launch cannot act before an exact PID publication.
        return True
    if os.name == 'nt':
        import forge_windows_custody
        return forge_windows_custody.wait_exit(directory) is not None
    return False


def _writer_ended(directory: Path) -> bool:
    import forge_recovery
    if forge_recovery.read_recovery(directory):
        return True
    request = _read_json(directory / "request.json", {}) or {}
    if request.get("status") == "queued" and not request.get("supervisor_pid"):
        return True
    if _failed_agent_start(directory, request):
        return True
    if not request.get('supervisor_pid') and request.get('wait_launch_id'):
        stop = _read_json(directory / 'stop.json', {}) or {}
        return bool(stop.get('state') == 'settled' and stop.get('result_sha256')
                    and stop['result_sha256'] == _result_identity(directory / 'result.json')
                    and _wait_stopped_before_launch(directory, request))
    pid = int(request.get("supervisor_pid") or 0)
    born = str(request.get("supervisor_started_at") or "")
    if (os.name == 'nt' and directory.parent.name == 'agents' and not (directory / 'stop.json').exists()
            and ((directory / 'windows-job.json').exists() or (directory / 'handoff.json').exists())):
        import forge_windows_custody
        return forge_windows_custody.wait_exit(directory) is not None
    if not pid or not born or _pid_alive(pid, born):
        return False
    if os.name == "nt":
        stop = _read_json(directory / "stop.json", {}) or {}
        return stop.get("state") == "settled"
    return _group_live_members(pid) is False


@frame_language.pinned
def _resume_agent(task_id: str, agent_id: str, expected_generation: str = "") -> dict:
    import forge_runtime
    with _mutation_lock(task_id) as beat:
        reason = _admission_reason(task_id)
        if reason:
            return {"status": "refused", "reason": reason}
        task = get(task_id) or {}
        if task.get("self_review") and not task.get("source_update"):
            import forge_review_chain
            return forge_review_chain.resume_critic(task, agent_id, expected_generation, beat)
        if task.get("source_update"):
            return {"status": "refused", "reason": frame_language.text('forge.workers.29')}
        original_parent = _parent_of(task_id, agent_id)
        if original_parent:
            reason = _admission_reason(task_id, str(_unit_dir(task_id, "agents", original_parent) / "request.json"))
            if reason:
                return {"status": "refused", "reason": reason}
        source = _unit_dir(task_id, "agents", agent_id)
        request = _read_json(source / "request.json", {}) or {}
        stop = _read_json(source / "stop.json", {}) or {}
        if request.get('node_id') and not original_parent:
            plan = forge_swarm.load(_task_dir(task_id))
            if any(n['id'] == request['node_id'] and n.get('mesh_cancel') for n in plan.get('nodes', [])):
                return {'status': 'refused', 'reason': 'mesh branch cancelled; spawn a new participant'}
        if stop.get("state") in {"pending", "unresolved"}:
            return {"status": "refused", "reason": "selected Stop has not settled"}
        progress = forge_runtime.read_progress(source)
        if expected_generation and progress.get("generation") != expected_generation:
            return {"status": "refused", "reason": frame_language.text('forge.workers.30')}
        if not request or not _writer_ended(source):
            return {"status": "unknown", "reason": frame_language.text('forge.workers.31')}
        if _bound_child_wait(source, request) and not (source / "result.json").exists():
            row = _unit_state(source)
            return {"status": row["status"], "reason": (row.get("liveness") or "child wait retained")
                    + "; a new unit would break ancestry"}
        for prior_path in (_task_dir(task_id) / "agents").glob("*/request.json"):
            prior_request = _read_json(prior_path, {}) or {}
            if (prior_request.get("previous_unit_id") == agent_id
                    and (prior_request.get("resume_of") == agent_id
                         or prior_request.get("continuation_source"))):
                plan = forge_swarm.load(_task_dir(task_id))
                if _reconcile_swarm_resume(task_id, plan, prior_request):
                    forge_swarm.save(_task_dir(task_id), plan)
                return {"status": _unit_state(prior_path.parent).get("status") or "unknown",
                        "agent_id": prior_path.parent.name, "previous_unit_id": agent_id,
                        "reason": frame_language.text('forge.workers.32')}
        result = _read_json(source / "result.json", {}) or {}
        if result.get("status") == "done":
            return {"status": "refused", "reason": frame_language.text('forge.workers.33')}
        never_started = result.get("never_started") is True
        checkpoint_source = None if never_started else source
        inherited = request.get('continuation_source') if never_started else None
        if never_started and 'continuation_source' in request:
            # A queued replacement that was stopped before launch has no
            # checkpoint of its own. Never restart its assignment from scratch.
            previous = str(request.get('previous_unit_id') or '')
            if (not re.fullmatch(r'agent-[A-Za-z0-9_.-]+', previous) or request.get('resume_of') != previous
                    or not _queued_checkpoint_resume(source, request, source.parent / previous,
                                              _read_json(source.parent / previous / 'request.json', {}) or {})):
                return {'status': 'refused', 'reason': frame_language.text('forge.workers.34')}
            checkpoint_source = Path(inherited['unit_dir']).resolve()
            if not _writer_ended(checkpoint_source):
                return {'status': 'unknown', 'reason': frame_language.text('forge.workers.31')}
        if checkpoint_source is not None:
            info = forge_runtime.continuation_info(checkpoint_source, allow_torn_tail=True)
            if not info.get('safe') or (inherited and any(inherited.get(k) != info[k]
                    for k in ('generation', 'checkpoint_sha256', 'journal'))):
                return {'status': 'refused', 'reason': frame_language.text('forge.workers.34')}
        # A resumed execution has a NEW durable identity. Its old Stop/result and
        # transcript remain intact, rather than silently reviving a terminal unit.
        unit = _id("agent")
        directory = _unit_dir(task_id, "agents", unit)
        resumed = {k: v for k, v in request.items() if k not in {
            "id", "supervisor_pid", "supervisor_started_at", "continuation_source", "queued_reason",
            "wait_launch_id", "process_identity"}}
        resumed.update(id=unit, created=_now(), status="queued", previous_unit_id=agent_id,
                       previous_result_sha256=_result_identity(source / "result.json"),
                       resume_of=agent_id)
        if checkpoint_source is not None:
            resumed["continuation_source"] = {"unit_dir": str(checkpoint_source.resolve()),
                "generation": info["generation"], "checkpoint_sha256": info["checkpoint_sha256"],
                "journal": info["journal"]}
            _atomic_json(directory / "resume.json", {"schema": 1, "journal": info["journal"],
                "generation": info["generation"], "checkpoint_sha256": info["checkpoint_sha256"],
                "authorized": True, "old_writer_ended": True, "task_control_permits": True})
        _queue_request(resumed, _agent_capacity(task_id, resumed) or frame_language.text('forge.workers.35'))
        _atomic_json(directory / "request.json", resumed)
        plan = forge_swarm.load(_task_dir(task_id))
        _reconcile_swarm_resume(task_id, plan, request)
        if _reconcile_swarm_resume(task_id, plan, resumed):
            forge_swarm.save(_task_dir(task_id), plan)
        _event(task_id, "agent_continuation_queued", agent_id=unit, previous_unit_id=agent_id)
        return {"status": "queued", "agent_id": unit, "previous_unit_id": agent_id,
                "reason": resumed["queued_reason"]}


class _WorkerGenerationChanged(ValueError):
    pass


def _stopped_agent_result(directory, request, prior, note):
    """After confirmed exit only, before hashing the new Stop result."""
    stopped = dict(prior or {}, status="stopped", stopped=_now(), finished=_now(), note=note)
    if not request.get("self_review"):
        return stopped
    stopped.update(complete=False, stop_reason="control_stopped")
    # No writer lock, recovery, snapshot scan or replay on the Stop path.
    # A missing/damaged checkpoint loses diagnostics, never the Stop itself.
    from forge_outcome import critic_assignment, critic_object, critic_version
    from forge_review_windows import interrupted
    try:
        tid = directory.parents[1].name
        task = get(tid) or {}
        path = directory / "checkpoint.json"
        if (task.get("id") != tid or not critic_assignment(task, request, directory.name)
                or path.is_symlink() or not path.is_file()):
            return stopped
        state = critic_object(path.read_bytes())
        critic_version(request, {}, state)
        subject = task["self_review"].get("subject_sha256")
        if subject and state.get("review_book", {}).get("subject_sha256") == subject:
            stopped.update(interrupted(state))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        pass  # The independent receipt readers still check the original checkpoint.
    return stopped


@frame_language.pinned
def _stop_agent_branch(task_id: str, agent_id: str, parent_id: str = "", *, expected_generation: str = "", pausing=False) -> tuple[str, set]:
    """Shared existing agent Stop path, retaining per-unit immutable history; a changed generation refuses."""
    import forge_recovery
    visited = set()
    try:
        with _mutation_lock(task_id):
            if expected_generation:
                import forge_runtime
                progress = forge_runtime.read_progress(_unit_dir(task_id, "agents", agent_id))
                if progress.get("generation") != expected_generation:
                    raise _WorkerGenerationChanged
            # The entire discovered subtree is fixed under the same admission lock.
            # Even an already-finished parent must fence children still running.
            if parent_id and (agent_id == parent_id or not _in_subtree(task_id, parent_id, agent_id)):
                return frame_language.text('forge.workers.87'), visited
            _recover_swarm_transfers(task_id)
            roots = {agent_id}
            plan = forge_swarm.load(_task_dir(task_id))
            changed = False
            for node in forge_mesh.branch(plan, agent_id):
                unit = node.get('agent_id')
                if unit and (_unit_dir(task_id, 'agents', unit) / 'request.json').is_file():
                    roots.add(unit)  # independently supervised, may itself have legacy children
                elif not pausing and not node.get('mesh_cancel'):
                    # There is no physical request to fence or checkpoint to resume.
                    # Keep this reservation closed even after the caller releases the lock.
                    node.update(status='stopped', mesh_cancel=dict(state='confirmed',
                                agent_id=unit or '', node_id=node['id'], by_agent_id=agent_id))
                    changed = True
            if changed:
                forge_swarm.save(_task_dir(task_id), plan)
            if not changed and not _unit_dir(task_id, 'agents', agent_id).is_dir():
                return frame_language.text('forge.workers.36', v1=agent_id), visited
            targets = [r["id"] for r in _units(task_id, "agents")
                       if any(_in_subtree(task_id, target, r['id']) for target in roots)]
            for unit in targets:
                directory = _unit_dir(task_id, "agents", unit)
                if forge_recovery.read_recovery(directory) or (directory/'custody-reboot-witness.json').exists():
                    continue
                if not (directory / "stop.json").exists():
                    _atomic_json(directory / "stop.json", {"requested_at": _now(),
                                 "requested_by": parent_id or "root", "target": agent_id,
                                 "state": "pending"})
    except TimeoutError as exc:
        return frame_language.text('forge.workers.37', v1=f'{exc}'), visited
    receipts = []
    # Deepest children first: each Forge worker has its OWN process session.
    for unit in sorted(targets, key=lambda x: _worker_depth(task_id, x), reverse=True):
        directory = _unit_dir(task_id, "agents", unit)
        visited.add(('agents', unit))
        if forge_recovery.read_recovery(directory):
            receipts.append(frame_language.text('forge.workers.38', v0=f'{unit}'))
            continue
        if os.name == 'nt' and (directory/'custody-reboot-witness.json').exists():
            receipts.append(_windows_stop(directory))
            continue
        # A synchronous command has its own process group, but its owning
        # handle lives in this worker. Ask it to stop before killing that
        # worker; an unresolved command must retain its live custodian.
        commands = [row for row in _units(task_id, 'processes')
                    if row.get('parent_unit_id') == unit and not row.get('custody_recovered')]
        for row in commands:
            process(task_id, 'stop', process_id=row['id'])
            visited.add(('processes', row['id']))
        checks = [row for row in _units(task_id, 'verifications')
                  if row.get('parent_unit_id') == unit and not row.get('custody_recovered')]
        for row in checks:
            verify(task_id, 'stop', verification_id=row['id'])
            visited.add(('verifications', row['id']))
        unresolved_commands = [row['id'] for row in commands
            if not (current := _unit_state(_unit_dir(task_id, 'processes', row['id']))).get('custody_recovered')
            and current.get('status')
            not in {'done', 'stopped', 'failed', 'timed_out', 'error'}]
        unresolved_commands += [row['id'] for row in checks
            if not (current := _unit_state(_unit_dir(task_id, 'verifications', row['id']))).get('custody_recovered')
            and current.get('status')
            not in (_TERMINAL_AGENT_STATES | {'passed', 'passed_with_skips', 'stale'})]
        request = _read_json(directory / "request.json", {}) or {}
        never_started = request.get('status') == 'queued' and not request.get('supervisor_pid')
        if unresolved_commands and not never_started:
            note = frame_language.text('forge.workers.39') + ','.join(unresolved_commands)
            receipt = _read_json(directory / 'stop.json', {}) or {}
            receipt.update(state='unresolved', observed_at=_now(), note=note)
            _atomic_json(directory / 'stop.json', receipt)
            receipts.append(f'{unit}: {note}')
            continue
        recovered = _windows_stop(directory, settle_stop=True)
        if recovered is not None:
            receipts.append(recovered)
            continue
        prior = _read_json(directory / "result.json")
        request = _read_json(directory / "request.json", {}) or {}
        previous_stop = _read_json(directory / "stop.json", {}) or {}
        if (isinstance(prior, dict) and prior.get("status") in _TERMINAL_AGENT_STATES
                and previous_stop.get("state") == "settled"
                and previous_stop.get("result_sha256") == _result_identity(directory / "result.json")):
            # Resume creates another unit identity. Rechecking other group
            # members must not replace this exact unit's proven Stop with
            # uncertainty merely because its stopped Windows PID is absent.
            receipts.append(frame_language.text('forge.workers.40', v0=f'{unit}'))
            continue
        stop_confirmed = False
        queued_without_pid = request.get("status") == "queued" and not request.get("supervisor_pid")
        wait_prelaunch = (not (directory / 'result.json').exists()
                          and _wait_stopped_before_launch(directory, request))
        if wait_prelaunch:
            outcome = frame_language.text('forge.execution.50')
            stop_confirmed = True
            _atomic_json(directory / 'result.json', _stopped_agent_result(directory, request, {}, outcome))
        elif _failed_agent_start(directory, request):
            outcome = frame_language.text('forge.delegate.not_started')
            stop_confirmed = True
        elif queued_without_pid or _unpublished_agent(directory, request):
            if request.get("status") == "starting":
                request["status"] = "queued"
                _atomic_json(directory / "request.json", request)
            if not isinstance(prior, dict):
                prior = {"status": "stopped", "finished": _now(), "never_started": True,
                         "note": frame_language.text('forge.workers.41')}
                _atomic_json(directory / "result.json", prior)
            outcome = frame_language.text('forge.workers.42')
            stop_confirmed = True
        elif (os.name == "nt" and request.get("supervisor_pid")
              and not _pid_alive(int(request["supervisor_pid"]), str(request.get("supervisor_started_at") or ""))
              and _snapshot_reviewer_has_no_children(task_id, request)):
            outcome = frame_language.text('forge.workers.43')
            stop_confirmed = True
            if not isinstance(prior, dict) or prior.get("status") not in _TERMINAL_AGENT_STATES:
                with _mutation_lock(task_id):
                    current_result = _read_json(directory / "result.json", {}) or {}
                    if current_result.get("status") not in _TERMINAL_AGENT_STATES:
                        _atomic_json(directory / "result.json", _stopped_agent_result(
                            directory, request, current_result, outcome))
        elif isinstance(prior, dict) and str(prior.get("status") or "") in _TERMINAL_AGENT_STATES:
            outcome = frame_language.text('forge.workers.44', v1=f"{prior.get('status')}")
            # A result is not process-death evidence. The worker may still be
            # unwinding (or have left a descendant); stop it when its bound
            # supervisor is observed alive, without rewriting the result.
            request = _read_json(directory / "request.json", {}) or {}
            pid = int(request.get("supervisor_pid") or 0)
            born = str(request.get("supervisor_started_at") or "")
            group_live = _group_live_members(pid) if pid and os.name != "nt" else None
            if pid and (_pid_alive(pid, born) or group_live is True):
                stopped = _kill_tree(pid, born, expect=str(directory / "request.json"))
                if _kill_tree_state(stopped) == "stopped":
                    remaining = (_group_live_members(pid) if os.name != "nt"
                                 else _pid_alive(pid, born))
                    if remaining is not False:
                        stopped = frame_language.text('forge.workers.45')
                stop_confirmed = _kill_tree_state(stopped) == "stopped"
                outcome += frame_language.text('forge.workers.46', v1=f'{stopped}')
            elif pid and group_live is False:
                stop_confirmed = True
            elif not pid:
                outcome += frame_language.text('forge.workers.47')
            elif group_live is None:
                outcome += frame_language.text('forge.workers.48')
        else:
            current = _unit_state(directory)
            pid = int(current.get("supervisor_pid") or 0)
            outcome = (_kill_tree(pid, str(current.get("supervisor_started_at") or ""),
                                  expect=str(directory / "request.json"))
                       if pid else frame_language.text('forge.workers.49'))
            # A successful signal/return code alone does not prove process exit.
            # Already gone without a result is LOST/UNKNOWN, not a clean stop.
            if _kill_tree_state(outcome) == "stopped" and _pid_alive(pid, str(current.get("supervisor_started_at") or "")):
                outcome = frame_language.text('forge.workers.50')
            if _kill_tree_state(outcome) == "stopped":
                stop_confirmed = True
                with _mutation_lock(task_id):
                    result_path = directory / "result.json"
                    current_result = _read_json(result_path)
                    if result_path.exists() and not isinstance(current_result, dict):
                        outcome = "worker result unreadable; терминальный статус НЕ записан"
                    elif not isinstance(current_result, dict) or str(current_result.get("status") or "") in _LIVE_UNIT_STATES:
                        # Keep a legacy partial result's observations while
                        # settling it. A concurrent terminal writer wins.
                        stopped = _stopped_agent_result(directory, request, current_result or prior, outcome)
                        _atomic_json(directory / "result.json", stopped)
                        emit_unit_event(task_id, unit, stopped,
                                        request=_read_json(directory / "request.json", {}) or {})
                    else:
                        outcome = frame_language.text('forge.workers.52')
            else:
                outcome += frame_language.text('forge.workers.53')
        receipt = _read_json(directory / "stop.json", {}) or {}
        receipt.update({"observed_at": _now(),
                        "state": "settled" if stop_confirmed else "unresolved",
                        "note": outcome,
                        "result_sha256": _result_identity(directory / "result.json")})
        if stop_confirmed:
            # A logical assignment survives a new physical launch. Pin Stop
            # to the request we actually fenced, not just its result bytes.
            receipt["request_sha256"] = _result_identity(directory / "request.json")
            if request.get('process_identity') is not None:
                receipt['process_identity'] = request['process_identity']
            if wait_prelaunch and not request.get('supervisor_pid'):
                receipt['unpublished_wait_sha256'] = _result_identity(directory / 'handoff.json')
        _atomic_json(directory / "stop.json", receipt)
        if (stop_confirmed and previous_stop.get("state") != "settled"
                and request.get("status") == "queued" and (get(task_id) or {}).get("linked_work")):
            cancelled = _read_json(directory / "result.json", {}) or {}
            if cancelled.get("never_started") is True:
                emit_unit_event(task_id, unit, cancelled, request=request)
        receipts.append(f"{unit}: {outcome}")
        _event(task_id, "agent_stopped" if stop_confirmed
               else "agent_stop_uncertain", agent_id=unit, summary=outcome)
    message = ("\n".join(receipts) + frame_language.text('forge.workers.54'))
    return message, visited


_RECOVERY_UNRESOLVED_STATES = _LIVE_UNIT_STATES | {"unknown", "lost", "queued", "stop_pending"}


def _recovery_outstanding(task_id: str) -> list[str]:
    """Whole-task units whose custody or outcome is still unresolved."""
    return [str(row["id"]) for kind in ("agents", "processes", "verifications")
            for row in _units(task_id, kind)
            if not row.get("custody_recovered")
            and row.get("status") in _RECOVERY_UNRESOLVED_STATES]


def _recovery_settlement(task_id: str, action: str) -> dict:
    """Close a recovered task queue once nothing unresolved remains.

    Recovery frees custody; it never writes a result. Without this step the
    queue keeps showing an ownerless active task forever after a successful
    recover, which reads as an unfinished cleanup. Only the status changes.
    """
    outstanding = _recovery_outstanding(task_id)
    task = get(task_id) or {}
    closed = False
    if (action == "recover" and not outstanding
            and not task.get('finish_pending')
            and task.get("status") in LIVE_TASK_STATUSES):
        task.update(status="stopped", finished=_now())
        _save_task(task)
        _event(task_id, "task_closed_after_recovery",
               summary="every unit custody-recovered; queue closed, results retained")
        closed = True
    return {"unresolved_units": outstanding, "task_closed": closed,
            "task_status": str(task.get("status") or "")}


def _recovery_reason(base: str, settlement: dict, *, selected: bool,
                     show_outstanding: bool) -> str:
    """Append the localized honest next step to a recovery control answer."""
    if settlement["task_closed"]:
        return base + " " + frame_language.text('forge.recovery.task_closed')
    if show_outstanding and settlement["unresolved_units"]:
        return (base + " " + frame_language.text('forge.recovery.remaining',
                v0=", ".join(settlement["unresolved_units"]))
                + " " + frame_language.text('forge.recovery.next_close'))
    if not selected and settlement["task_status"] in LIVE_TASK_STATUSES:
        return base + " " + frame_language.text('forge.recovery.close_hint')
    return base


@frame_language.pinned
def control(task_id: str, action: str, agent_id: str = "", expected_generation: str = "",
            host_binding: str = "", reason: str = "") -> dict:
    """Owner/coordinator control. Submission is not an assertion of process exit."""
    action = str(action or "").lower()
    if action not in {"stop", "pause", "resume", "prepare_recovery", "recover"}:
        return {"status": "refused", "reason": "action: stop | pause | resume | prepare_recovery | recover"}
    if agent_id and not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", agent_id):
        return {"status": "refused", "reason": frame_language.text('forge.workers.56')}
    if action in {'prepare_recovery', 'recover'}:
        if sys.platform.startswith('linux'):
            import forge_recovery
            return forge_recovery.recovery_control(sys.modules[__name__], task_id, action,
                agent_id, expected_generation, host_binding=host_binding, reason=reason)
        import forge_windows_custody
        return forge_windows_custody.recovery_control(sys.modules[__name__], task_id, action,
            agent_id, expected_generation, host_binding=host_binding, reason=reason)
    return _control_linked(task_id, action, agent_id, expected_generation, set())


def _control_linked(task_id, action, agent_id, generation, visited):
    if task_id in visited:
        return {"status": "unknown", "reason": "cyclic coordinator task linkage"}
    visited.add(task_id)
    result = _control_task(task_id, action, agent_id, generation)
    if action in {"stop", "pause"} and not agent_id and result.get("status") != "refused":
        # Parent mutation is complete. Never hold two task locks at once.
        children = []
        for path in sorted(TASKS_DIR.glob("*/task.json")):
            task = _read_json(path, {}) or {}
            if not isinstance(task, dict) or task.get("coordinator_task_id") != task_id:
                continue
            child = path.parent.name
            if task.get("id") != child or not re.fullmatch(r"code-[A-Za-z0-9_.-]+", child):
                receipt = {"status": "unknown", "reason": "invalid coordinator task identity"}
            else:
                receipt = _control_linked(child, action, "", "", visited)
            children.append({"task_id": child, "receipt": receipt})
        if children:
            result["linked_tasks"] = children
            if any(c["receipt"].get("status") in {"unknown", "refused"} for c in children):
                result.update(status="unknown", reason="unconfirmed review or merge control")
    return result


def _control_task(task_id, action, agent_id, expected_generation):
    if action == "resume" and agent_id:
        return _resume_agent(task_id, agent_id, expected_generation)
    with _mutation_lock(task_id):
        task = get(task_id)
        if not task:
            return {"status": "refused", "reason": frame_language.text('forge.lifecycle.178')}
        if agent_id:
            if action == 'pause' and not (_unit_dir(task_id, 'agents', agent_id) / 'request.json').is_file():
                return {'status': 'refused', 'reason': frame_language.text('forge.workers.86', v1=agent_id)}
            import forge_runtime
            progress = forge_runtime.read_progress(_unit_dir(task_id, "agents", agent_id))
            if expected_generation and progress.get("generation") != expected_generation:
                return {"status": "refused", "reason": frame_language.text('forge.workers.57')}
        else:
            if task.get("status") not in LIVE_TASK_STATUSES and action != "stop":
                return {"status": "refused", "reason": frame_language.text('forge.workers.58')}
            import contextlib
            import step_control
            control_path = _task_dir(task_id) / "control.json"
            guard = step_control.request_lock(control_path) if task.get("linked_work") else contextlib.nullcontext()
            with guard:
                previous = _read_json(_task_dir(task_id) / "control.json", {}) or {}
                if action == "resume":
                    if previous.get("action") != "pause":
                        return {"status": "refused", "reason": frame_language.text('forge.workers.59')}
                    _atomic_json(_task_dir(task_id) / "control.json", {"action": "resume", "at": _now()})
                    return {"status": "resumed", "reason": frame_language.text('forge.workers.60')}
                _atomic_json(_task_dir(task_id) / "control.json", {"action": action, "at": _now()})
            if action == "stop" and task.get("status") in LIVE_TASK_STATUSES:
                task.update(status="stopped", finished=_now())
                _save_task(task)
        rows = _units(task_id, "agents")
        targets = [agent_id] if agent_id else [r["id"] for r in rows if not r.get("parent_unit_id")]
        if not agent_id:
            for row in rows:
                if not any(_in_subtree(task_id, target, row["id"]) for target in targets):
                    targets.append(row["id"])  # orphan/corrupt ancestry is still group-owned
    receipts = []
    visited = set()
    for unit in targets:
        try:
            kwargs = {"expected_generation": expected_generation} if agent_id and expected_generation else {}
            if action == 'pause':
                kwargs['pausing'] = True
            message, stopped_units = _stop_agent_branch(task_id, unit, **kwargs)
        except _WorkerGenerationChanged:
            return {"status": "refused", "reason": frame_language.text('forge.workers.57')}
        receipts.append(message)
        visited.update(stopped_units)
    # Detached commands/checks are part of group Stop. Unit Stop also owns the
    # jobs recorded from its subtree; legacy task-scoped jobs remain group-owned.
    scope = {agent_id}
    if agent_id:
        scope.update(n['agent_id'] for n in forge_mesh.branch(forge_swarm.load(_task_dir(task_id)), agent_id)
                     if n.get('agent_id'))

    def owned(kind, row):
        if not agent_id:
            return True
        owner = str(row.get("id") if kind == "agents" else row.get("parent_unit_id") or "")
        return bool(owner) and any(_in_subtree(task_id, target, owner) for target in scope)

    for kind, key, fn in (("processes", "process_id", process),
                          ("verifications", "verification_id", verify)):
        for row in _units(task_id, kind):
            if owned(kind, row) and (kind, row['id']) not in visited:
                receipts.append(fn(task_id, "stop", **{key: row["id"]}))
    unknown = [r["id"] for kind in ("agents", "processes", "verifications")
               for r in _units(task_id, kind) if owned(kind, r) and not r.get('custody_recovered') and r.get("status") in
               (_LIVE_UNIT_STATES | {"unknown", "lost", "queued"})]
    value = {"status": "unknown" if unknown else "settled", "action": action,
             "task_id": task_id, "agent_id": agent_id, "unknown_units": unknown, "receipts": receipts}
    if (action == "stop" and not agent_id and not unknown
            and any(row.get("custody_recovered") for kind in ("agents", "processes", "verifications")
                    for row in _units(task_id, kind))):
        # Closing a task whose queue was cleared by custody recovery: say what
        # honest continuation looks like, so a settled Stop is not read as a
        # license to replay the retained unsafe checkpoint.
        value["note"] = frame_language.text('forge.recovery.stopped_recovered')
    _event(task_id, "group_control", summary=f"{action}: {value['status']}")
    return value


def _empty_reservation(d: Path) -> bool:
    return (d.is_dir() and not d.is_symlink()
            and all(re.fullmatch(r'request\.json\.(?:[0-9]+\.)?[a-z0-9_]+\.tmp', p.name)
                    and p.is_file() and not p.is_symlink() for p in d.iterdir()))


class _DeferredSpawn(str):
    """Public diagnostic plus an internal retry signal for an unpublished reservation."""


def _agent_list(task_id, parent_id, offset, limit, list_sha256):
    """A live, scoped roster. Pin membership/order, not mutable progress."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
        return json.dumps({"ok": False, "error": frame_language.text('forge.delegate.list_range')})
    rows = _worker_tree(task_id)
    if parent_id:
        rows = [r for r in rows if r["id"] != parent_id and _in_subtree(task_id, parent_id, r["id"])]
    # Keep newest first within each group. Resolve second-resolution ties
    # independently of directory enumeration, including between page calls.
    rows.sort(key=lambda r: (r.get("created", ""), r["id"]), reverse=True)
    def priority(row):
        status = row.get("status")
        if status in _LIVE_UNIT_STATES or status == "queued":
            return 0
        return 2 if status in _TERMINAL_AGENT_STATES else 1

    rows.sort(key=priority)
    order = hashlib.sha256(json.dumps([r["id"] for r in rows]).encode()).hexdigest()
    if list_sha256 and list_sha256 != order:
        return json.dumps({"ok": False, "error": frame_language.text('forge.delegate.roster_changed')})
    if offset > len(rows):
        return json.dumps({"ok": False, "error": frame_language.text('forge.delegate.roster_offset')})
    page = {"total": len(rows), "nonterminal": sum(r.get("status") not in _TERMINAL_AGENT_STATES for r in rows),
            "list_sha256": order, "offset": offset, "next_offset": None, "rows": []}
    for row in rows[offset:offset + min(limit, 30)]:
        item = {k: row.get(k) for k in ("id", "status", "parent_unit_id", "role", "result_sha256")}
        brief = str(row.get("brief") or "")
        item["brief"] = brief[:96]
        if len(brief) > 96:
            item["brief_chars"] = len(brief)
        page["rows"].append(item)
        # Account for JSON escapes, not just the length of the raw briefs.
        if len(json.dumps(page, ensure_ascii=False)) > 3900 and len(page["rows"]) > 1:
            page["rows"].pop()
            break
    end = offset + len(page["rows"])
    page["next_offset"] = end if end < len(rows) else None
    return json.dumps(page, ensure_ascii=False)


def _agent_poll_body(result, state, metadata, budget, raw_size):
    """Keep the exact answer ahead of bulky evidence. Never pass a cut answer as complete."""
    def render(fields):
        return json.dumps(fields, ensure_ascii=False, indent=2)

    source = result if result is not None else {k: v for k, v in state.items() if k != "goal"}
    # Do not reserialize megabytes of tool output just to discard the trace.
    if raw_size <= 4 * budget:
        # On a compact model view the head survives even when the middle of
        # the worker log/diff does not. Keep identity and answer together.
        head = {k: metadata[k] for k in ("agent_id", "status", "result_sha256", "request_sha256")}
        if "result" in source:
            head["result"] = source["result"]
        body = render({**head, **source, **metadata})
        if len(body) <= budget:
            return body
    keys = ("status", "agent_id", "parent_unit_id", "result_sha256", "request_sha256")
    view = {key: metadata[key] for key in keys}
    view["view_truncated"] = True
    view["custody_recovered"] = metadata["custody_recovered"]
    if metadata.get('continuation_available') is False:
        view.update(result_truncated=True, continuation_available=False, continuation=metadata['continuation'])
    if result is not None:
        view["detail"] = frame_language.text('forge.delegate.detail')
        _fill_result_preview(view, result, render, budget)
    else:
        view["detail"] = frame_language.text('forge.delegate.no_result')
    for key in ("liveness", "current_disposition", "progress", "continuation"):
        if len(render({**view, key: metadata[key]})) <= budget:
            view[key] = metadata[key]
    return render(view)


def delegate_answer(task_id: str, parent_path: str, child: str, digest: str) -> str:
    """The answer only, from the same authorized descendant record as payload."""
    parent, _ = _worker_parent(task_id, parent_path)
    if (not parent or not isinstance(child, str) or not re.fullmatch(r'agent-[A-Za-z0-9_.-]+', child)
            or child == parent or not _in_subtree(task_id, parent, child)):
        raise ValueError('not a descendant of this worker')
    raw = (_unit_dir(task_id, 'agents', child) / 'result.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('child result changed')
    result = json.loads(raw)
    if not isinstance(result, dict) or not isinstance(result.get('result'), str):
        raise ValueError('no child answer text')
    return result['result']


def _agent_record_page(value, budget):
    """The outer JSON may escape each source character. Keep the cursor inside the page."""
    body = json.dumps(value, ensure_ascii=False)
    while len(body) > budget:
        text = value["text"][:len(value["text"]) // 2]
        value = {**value, "text": text, "next_offset": value["offset"] + len(text)}
        body = json.dumps(value, ensure_ascii=False)
    return body


@frame_language.pinned
def agent(task_id: str, action: str, agent_id: str = "", brief: str = "",
          role: str = "worker", max_iters: int = 0, tail: int = 10000,
          node_id: str = "", owns: list[str] | None = None,
          spawned_by: str = "", model: str = "", result_sha256: str = "",
          disposition: str = "", _parent_request_path: str = "", phase: str = "",
          success_criteria: list[str] | None = None, previous_unit_id: str = "",
          payload_sha256: str = '', kind: str = 'payload', offset: int = 0,
          limit: int = 8000, after_seq: int = 0, sources: list[dict] | None = None,
          *, list_sha256: str = "", _durable_wait: bool = False) -> str:
    task, root, err = _control_root(task_id, action)
    if err:
        return err
    assert task is not None and root is not None
    action = str(action or "list").strip().lower()
    try:
        parent_id, parent_request = _worker_parent(task_id, _parent_request_path)
    except (ValueError, OSError) as exc:
        return frame_language.text('forge.workers.61', v1=f'{exc}')
    legacy = bool(parent_id and not delegate_pages_enabled(parent_request))
    if action == "list":
        if not legacy:
            return _agent_list(task_id, parent_id, offset, limit, list_sha256)
        rows = _worker_tree(task_id)
        rows = [r for r in rows if _in_subtree(task_id, parent_id, r["id"]) and r["id"] != parent_id]
        return "\n".join(f"{r['id']} [{r.get('status')}] parent={r.get('parent_unit_id') or '-'} "
                         f"sha256={r.get('result_sha256') or '-'} {r.get('role')}: {r.get('brief')}"
                          for r in rows[:30]) or frame_language.text('forge.workers.63')
    if action == "tick":
        if parent_id:
            return frame_language.text('forge.workers.64')
        return json.dumps(tick_queued(task_id), ensure_ascii=False)
    if action == "spawn":
        role = str(role or "worker").strip().lower()
        if parent_id and node_id:
            return 'Use mesh spawn for a named participant; delegate cannot claim a reservation.'
        if task.get("self_review") and (role != "reviewer" or parent_id):
            return frame_language.text('forge.workers.65')
        if task.get("source_update") and (role != "worker" or parent_id):
            return frame_language.text('forge.workers.66')
        if role not in {"scout", "worker", "reviewer"}:
            return "role: scout | worker | reviewer"
        if parent_id and parent_request.get("role") != "worker" and role == "worker":
            return frame_language.text('forge.workers.68')
        brief = str(brief or "").strip()
        if not brief:
            return frame_language.text('forge.workers.69')
        # Явный agent_id — резервация swarm-узла: узел сохраняет устойчивую
        # идентичность между резервацией и спавном (восстановление после рестарта).
        unit_id = str(agent_id or "").strip() or _id("agent")
        if not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", unit_id):
            return frame_language.text('forge.workers.70')
        d = _unit_dir(task_id, "agents", unit_id)
        try:
            # Same durable task mutex for root/DAG/nested workers and stop fences. The
            # reservation, admission decision and Popen are a single short transaction.
            with _mutation_lock(task_id) as beat:
                reason = _admission_reason(task_id, _parent_request_path)
                if reason:
                    return _DeferredSpawn(frame_language.text('forge.workers.71', v1=reason))
                task, root, reason = _task_root(task_id)
                if reason:
                    return frame_language.text('forge.workers.71', v1=f'{reason}')
                assert task is not None and root is not None
                _worker_script(task)
                if node_id and not parent_id:
                    current_plan = forge_swarm.refresh(
                        _task_dir(task_id), lambda aid: _agent_snapshot(task_id, aid))
                    nodes = {node["id"]: node for node in current_plan.get("nodes", [])}
                    node = nodes.get(node_id)
                    if (not node or node.get('mesh_cancel') or node.get("agent_id") != unit_id
                            or node.get("status") not in {"starting", "lost"}):
                        return frame_language.text('forge.workers.72')
                    reason = forge_swarm.dependency_reason(node, nodes)
                    if reason:
                        return frame_language.text('forge.workers.73', v1=f'{reason}')
                if task.get("source_update") and list((_task_dir(task_id) / "agents").glob("*/request.json")):
                    return frame_language.text('forge.workers.74')
                if d.exists() and not (node_id and not parent_id and _empty_reservation(d)):
                    return (frame_language.text('forge.workers.75', v1=f'{unit_id}', v3=f"{_unit_state(d).get('status')}"))
                if not re.fullmatch(r"agent-[0-9a-f]{8}", unit_id):
                    # An old non-minted ID is still readable/duplicate-protected;
                    # only a NEW worker must carry Forge's current identity form.
                    return frame_language.text('forge.workers.76')
                if node_id and not parent_id:
                    for existing in (_task_dir(task_id) / "agents").glob("*/request.json"):
                        prior_node = _read_json(existing, {}) or {}
                        if (prior_node.get("node_id") == node_id
                                and not prior_node.get("parent_unit_id")):
                            history = forge_swarm.load(_task_dir(task_id))
                            node = next((n for n in history.get("nodes", []) if n.get("id") == node_id), {})
                            old_ids = {n.get("agent_id") for n in node.get("attempts", [])}
                            if not previous_unit_id or existing.parent.name not in old_ids:
                                return f"Swarm node {node_id} already has unit {existing.parent.name}; no duplicate spawn."
                parents = []
                if parent_id:
                    # Read the durable request again under the same lock as stop; no stale
                    # in-memory copy can resurrect a fenced ancestor after the stop returns.
                    current = parent_id
                    seen: set[str] = set()
                    while current and current not in seen:
                        seen.add(current)
                        ancestor = _unit_dir(task_id, "agents", current)
                        if (ancestor / "stop.json").exists():
                            return frame_language.text('forge.workers.78', v1=f'{current}')
                        if (ancestor / "result.json").exists():
                            return frame_language.text('forge.workers.79', v1=f'{current}')
                        verified_id, durable_parent = _worker_parent(task_id, str(ancestor / "request.json"))
                        if verified_id != current or durable_parent.get("root") != str(root):
                            return frame_language.text('forge.workers.115')
                        parents.append(durable_parent)
                        current = str(durable_parent.get("parent_unit_id") or "")
                    if current:
                        return frame_language.text('forge.workers.80')
                    parent_request = parents[0]
                    if parent_request.get("role") != "worker" and role == "worker":
                        return frame_language.text('forge.workers.68')
                request = {
                    "id": unit_id, "task_id": task_id, "goal": task.get("goal"),
                    "run_context": (None if task.get("self_review") or task.get("source_update") else
                                    parent_request.get("run_context") if parent_id else
                                    task.get("run_context")),
                    "root": str(root), "proposal_id": task.get("proposal_id") or "",
                    "role": role, "brief": brief, "model": str(model or "").strip(),
                    "max_iters": max(0, int(max_iters or 0)),
                    "node_id": str(node_id or ""), "owns": list(owns or []),
                    "phase": str(phase or ""), "success_criteria": list(success_criteria or []),
                    "previous_unit_id": str(previous_unit_id or ""),
                    "parent_unit_id": parent_id,
                    # Legacy provenance only; not an authority/lineage input.
                    "spawned_by": str(spawned_by or ""),
                    "created": _now(), "status": "starting", "supervisor_publication_required": True,
                }
                if not task.get("device_id") and task.get("scope", "self") == "self":
                    request["checkout_identity"] = _checkout_identity(task)
                if task.get("self_review"):
                    request["self_review"] = dict(task["self_review"])
                if task.get("source_update"):
                    request["source_update"] = dict(task["source_update"])
                if task.get("self_review") or task.get("source_update"):
                    if sources:
                        return frame_language.text('forge.workers.116')
                else:
                    context = _ordinary_worker_context(task, root, parents, sources)
                    request["worker_context"] = context
                    request["goal"] = (context["governing"] or {}).get("goal")
                    if node_id and not parent_id:
                        request.update(mesh_version=1, mesh_inputs=forge_mesh_runtime.inputs(
                            sys.modules[__name__], task_id, node, nodes))
                req = d / "request.json"
                # After the reservation lock was released, a waiter may have
                # reclaimed this plan slot. Keep the same attempt in the queue.
                reason = ''
                if node_id and not parent_id and forge_swarm.full(current_plan,
                        forge_swarm.occupied(current_plan, queued=False, exclude=node_id)):
                    reason = frame_language.text('mesh.full')
                reason = reason or _agent_capacity(task_id, request)
                if reason:
                    _queue_request(request, reason)
                    _atomic_json(req, request)
                    _event(task_id, "agent_queued", agent_id=unit_id, summary=reason)
                    message = frame_language.text('forge.workers.81', v1=unit_id, v3=role, v5=reason)
                    if parent_id:
                        message += ' ' + frame_language.text('forge.delegate.hint', unit=unit_id)
                    return message
                _atomic_json(req, request)
                try:
                    # Only direct spawn reports the error in this turn.
                    pid = _launch_agent_unlocked(task_id, d, request, beat, report_inline=True)
                except Exception as exc:
                    key = 'forge.delegate.failed' if _failed_agent_start(d, request) else 'forge.delegate.unknown'
                    return frame_language.text(key, unit=unit_id, error=f'{type(exc).__name__}: {exc}')
        except TimeoutError as exc:
            return _DeferredSpawn(frame_language.text('forge.workers.83', v1=str(exc)))
        except (ValueError, ImportError, OSError) as exc:
            return frame_language.text('forge.workers.83', v1=f'{exc}')
        _event(task_id, "agent_spawned", agent_id=unit_id, role=role,
               summary=f"{unit_id} {role}: {brief[:120]}")
        return (frame_language.text('forge.workers.84', v1=f'{unit_id}', v3=f'{role}', v5=f'{pid}'))
    d = _unit_dir(task_id, "agents", agent_id)
    if not re.fullmatch(r"agent-[A-Za-z0-9_.-]+", agent_id):
        return frame_language.text('forge.workers.85')
    if action == "stop":
        return _stop_agent_branch(task_id, agent_id, parent_id)[0]
    if not d.is_dir() or _empty_reservation(d):
        return frame_language.text('forge.workers.86', v1=f'{agent_id}')
    if parent_id and (agent_id == parent_id or not _in_subtree(task_id, parent_id, agent_id)):
        return frame_language.text('forge.workers.87')
    if action in {'payload','events'}:
        import forge_runtime
        if parent_id and (action != 'payload' or kind != 'result'):
            return json.dumps({'ok': False, 'error': frame_language.text('forge.delegate.descendants')})
        if action == 'payload' and kind == 'result' and (
                type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1):
            return json.dumps({'ok': False, 'error': frame_language.text('forge.delegate.page_range')})
        if (action == 'payload' and kind == 'result' and payload_sha256 and result_sha256
                and payload_sha256 != result_sha256):
            return json.dumps({'ok':False,'error':frame_language.text('forge.workers.88')})
        digest = payload_sha256 or (result_sha256 if kind == 'result' else '')
        try:
            value=(forge_runtime.read_record(d,digest,kind,offset,limit) if action=='payload'
                   else forge_runtime.read_events(d,after_seq,limit))
        except (ValueError, OSError) as exc:
            return json.dumps({'ok':False,'error':str(exc),'action':action,
                               'next_action':frame_language.text('forge.delegate.read_next' if kind == 'result'
                                                                 else 'forge.workers.89')}, ensure_ascii=False)
        if action == 'payload' and kind == 'result':
            return _agent_record_page(value, 12_000 if parent_id else 4000)
        return json.dumps(value,ensure_ascii=False)
    state = _unit_state(d)
    if action in {"pause", "resume"}:
        if parent_id:
            return frame_language.text('forge.workers.90')
        return json.dumps(control(task_id, action, agent_id=agent_id), ensure_ascii=False)
    if action == "poll":
        log = _tail(d / "supervisor.log", max(500, min(int(tail or 10000), 30000)))
        try:
            raw_result = (d / "result.json").read_bytes()
            result = json.loads(raw_result)
            if not isinstance(result, dict):
                raise ValueError("worker result is not an object")
            result_digest = hashlib.sha256(raw_result).hexdigest()
        except (OSError, ValueError):
            result, result_digest = None, ""
        import forge_runtime
        # Only the checkpoint inspection is observational. A refusal here says
        # nothing about the outcome of an effect in the parent or the worker.
        try:
            continuation = forge_runtime.continuation_info(d)
        except forge_runtime.ContinuationRefused as exc:
            continuation = {"safe": False, "code": "continuation_refused", "reason": str(exc)}
        unit = _agent_snapshot(task_id, agent_id, state)
        snapshot = {
            "progress": forge_runtime.read_progress(d),
            "continuation": continuation,
            "current_disposition": unit["current_disposition"],
            "status": state.get("status"), "liveness": state.get("liveness"),
            "custody_recovered": bool(state.get("custody_recovered")),
            "agent_id": agent_id, "parent_unit_id": _parent_of(task_id, agent_id),
            "result_sha256": result_digest, "request_sha256": _result_identity(d / "request.json"),
            "dispositions": unit["dispositions"],
        }
        refused = continuation.get("code") == "continuation_refused"
        if refused:
            snapshot["continuation_available"] = False
        paged = parent_id and not legacy
        body = _agent_poll_body(result, state, snapshot, 10_000 if paged else 20_000,
                                len(raw_result) if result is not None else 0)
        separator = "\n--- worker log ---\n"
        log = log or frame_language.text('forge.workers.92')
        remaining = (12_000 if paged else 40_000) - len(body) - len(separator)
        return body + separator + (log[-remaining:] if refused else _cap(log, remaining))
    if action == "disposition":
        if parent_id and _parent_of(task_id, agent_id) != parent_id:
            return frame_language.text('forge.workers.93')
        if disposition not in {"integrated", "irrelevant", "deferred"}:
            return "disposition: integrated | irrelevant | deferred"
        if not re.fullmatch(r"[0-9a-f]{64}", result_sha256 or ""):
            return frame_language.text('forge.workers.95')
        try:
            with _mutation_lock(task_id):
                observed = _result_identity(d / "result.json")
                if not observed or observed != result_sha256:
                    return frame_language.text('forge.workers.96', v1=f"{observed or '-'}")
                value = _read_json(d / "result.json")
                if not isinstance(value, dict) or value.get("status") not in _TERMINAL_AGENT_STATES:
                    return frame_language.text('forge.workers.97')
                receipt = {"at": _now(), "parent_unit_id": parent_id,
                           "child_unit_id": agent_id, "result_sha256": observed,
                           "disposition": disposition}
                # Revisions are append-only: deferred may later become integrated,
                # but the earlier judgment and exact old result remain readable.
                previous = _agent_snapshot(task_id, agent_id).get("current_disposition") or {}
                if previous.get("disposition") == disposition:
                    return json.dumps(previous, ensure_ascii=False)
                revision = int(previous.get("revision") or (1 if previous else 0)) + 1
                receipt.update(revision=revision, supersedes=previous.get("record") or "")
                path = d / f"disposition-{parent_id or 'root'}-{observed}-r{revision:06d}.json"
                receipt["record"] = path.name
                _atomic_json(path, receipt)
                _event(task_id, "agent_disposition", agent_id=agent_id,
                       parent_unit_id=parent_id, disposition=disposition, result_sha256=observed)
                return json.dumps(receipt, ensure_ascii=False)
        except TimeoutError as exc:
            return frame_language.text('forge.workers.98', v1=f'{exc}')
    if action == "wait":
        return _wait_worker_child(task_id, _parent_request_path, agent_id, durable=_durable_wait)
    return "action: spawn | poll | payload | events | stop | pause | resume | tick | disposition | list"


def mesh_mail(request_path, after=0):
    return forge_mesh_runtime.mail(sys.modules[__name__], request_path, after)


def mesh_command(task_id, action, args, request_id, request_path):
    value = forge_mesh_runtime.command(sys.modules[__name__], task_id, action, args, request_id, request_path)
    return json.dumps(value, ensure_ascii=False)


@frame_language.pinned
def swarm(task_id: str, action: str = "status", plan: str = "", node_id: str = "",
          kind: str = "finding", message: str = "", files: list[str] | None = None,
          max_parallel: int | None = None, result_sha256: str = "", _parent_request_path: str = "",
          *, _mesh_pump: bool = False) -> str:
    """Coordinate fresh-context workers as a persistent dependency graph."""
    task, root, err = _task_root(task_id)
    if err:
        return err
    assert task is not None and root is not None
    action = str(action or "status").strip().lower()
    directory = _task_dir(task_id)

    def agent_state(aid: str) -> dict:
        path = _unit_dir(task_id, "agents", aid)
        return _agent_snapshot(task_id, aid) if path.is_dir() else {"status": "lost"}

    if action == 'cast':
        try:
            return json.dumps(forge_swarm.cast(json.loads(plan)), ensure_ascii=False)
        except (ValueError, TypeError) as exc:
            return frame_language.text('forge.workers.107', v1=str(exc))
    if action in {'spawn', 'send', 'cancel', 'view', 'read'}:
        try:
            args = json.loads(plan or '{}')
            if not isinstance(args, dict):
                raise ValueError('plan must be a JSON object')
            return mesh_command(task_id, action, args, args.pop('request_id', ''), _parent_request_path)
        except ValueError as exc:
            return frame_language.text('forge.workers.107', v1=str(exc))
    if action == "checkpoint":
        try:
            value = json.loads(plan or message or "{}")
            if plan and message and message.lstrip().startswith('{'):
                if json.loads(message) != value:
                    raise ValueError(frame_language.text('forge.workers.100'))
            if not isinstance(value, dict) or not str(value.get("next_action") or "").strip():
                raise ValueError(frame_language.text('forge.workers.101'))
            with _mutation_lock(task_id):
                reason = _admission_reason(task_id)
                if reason:
                    return frame_language.text('forge.workers.102', v1=f'{reason}')
                previous = _read_json(directory / "coordinator-checkpoint.json", {}) or {}
                revision = int(previous.get("revision") or 0) + 1
                value.update(task_id=task_id, goal=task.get("goal"),
                             success_criteria=task.get("success_criteria") or [],
                             revision=revision, at=_now())
                _atomic_json(directory / "coordinator-checkpoints" / f"{revision:06d}.json", value)
                _atomic_json(directory / "coordinator-checkpoint.json", value)
            return json.dumps(value, ensure_ascii=False)
        except (ValueError, TimeoutError) as exc:
            return frame_language.text('forge.workers.103', v1=f'{exc}')
    if action == "rework":
        try:
            with _mutation_lock(task_id):
                reason = _admission_reason(task_id)
                if reason:
                    return frame_language.text('forge.workers.104', v1=f'{reason}')
                _recover_swarm_transfers(task_id)
                if forge_swarm.refresh(directory, agent_state).get('started'):
                    (directory / 'mesh.pending').touch()
                return forge_swarm.summary(forge_swarm.rework(directory, node_id, message, result_sha256))
        except (ValueError, TimeoutError) as exc:
            return frame_language.text('forge.workers.105', v1=f'{exc}')
    if action == "plan":
        try:
            with _mutation_lock(task_id):
                reason = _admission_reason(task_id)
                if reason:
                    return frame_language.text('forge.workers.106', v1=f'{reason}')
                created = forge_swarm.create(directory, plan, max_parallel=max_parallel)
        except ValueError as exc:
            return frame_language.text('forge.workers.107', v1=f'{exc}')
        _event(task_id, "swarm_planned", summary=f"{len(created.get('nodes') or [])} nodes")
        return forge_swarm.summary(created)
    if action == "signal":
        try:
            with _mutation_lock(task_id):
                if _parent_request_path:
                    decision = _worker_control_unlocked(_parent_request_path)
                    if not decision["allowed"]:
                        return frame_language.text('forge.workers.108', v1=decision['reason'])
                row = forge_swarm.signal(directory, node_id=node_id, kind=kind, message=message,
                                         files=files or [])
        except (ValueError, TimeoutError) as exc:
            return frame_language.text('forge.workers.108', v1=str(exc))
        _event(task_id, "swarm_signal", node_id=node_id, signal_kind=kind,
               summary=f"{kind}: {(message or ','.join(files or []))[:160]}")
        return json.dumps(row, ensure_ascii=False, indent=2)
    if action in {"start", "tick"}:
        if not _mesh_pump:
            tick_queued(task_id)
        launched = []
        with _mutation_lock(task_id):
            reason = _admission_reason(task_id)
            if reason:
                return frame_language.text('forge.workers.109', v1=f'{reason}')
            current = forge_swarm.refresh(directory, agent_state)
            if not current:
                return frame_language.text('forge.workers.110')
            # Both halves of the reservation/crash recovery window are read and
            # committed in ONE task transaction, like status refresh and rework.
            before = json.dumps(current, sort_keys=True)
            if not _mesh_pump:
                (directory / 'mesh.pending').touch()
                current['started'] = True
                for node in current['nodes']:
                    if node.get('status') == 'admission_failed':
                        node.update(status='pending')
                        node.pop('error', None)
            for node in current.get("nodes") or []:
                if (not node.get('mesh_cancel') and node.get("status") in {"starting", "lost"}
                        and node.get("agent_id")):
                    unit = _unit_dir(task_id, "agents", str(node["agent_id"]))
                    if not (unit / "request.json").exists():
                        node["reserved_agent_id"] = node["agent_id"]
                        node["status"] = "pending"
                        node["agent_id"] = ""
                        node.pop("finished", None)
            pending_nodes = [n for n in current.get("nodes", [])
                             if not n.get('mesh_cancel') and not n.get("agent_id") and n.get("status") == "pending"]
            if pending_nodes:
                pending_by_id = {str(n["id"]): n for n in pending_nodes}
                historical = {str(n["id"]): {a.get("agent_id") for a in n.get("attempts", [])}
                              for n in pending_nodes}
                recovered: dict[str, list[tuple[str, dict]]] = {}
                for unit_dir in (_task_dir(task_id) / "agents").glob("agent-*"):
                    req = _read_json(unit_dir / "request.json", {}) or {}
                    nid = str(req.get("node_id") or "")
                    if nid in pending_by_id and not req.get("parent_unit_id"):
                        node = pending_by_id[nid]
                        if (unit_dir.name in historical[nid]
                                or (node.get("reserved_agent_id") and unit_dir.name != node["reserved_agent_id"])
                                or str(req.get("previous_unit_id") or "") != str(node.get("previous_unit_id") or "")):
                            continue
                        recovered.setdefault(nid, []).append((unit_dir.name, req))
                for node in pending_nodes:
                    candidates = recovered.get(str(node["id"]), [])
                    if len(candidates) > 1:
                        node.update(status="blocked_identity", error=frame_language.text('forge.workers.111', v1=f'{[u for u, _ in candidates]}'))
                    elif candidates:
                        unit, req = candidates[0]
                        node.update(agent_id=unit, reserved_agent_id=unit, status="starting",
                                    started=req.get("created") or _now())
                        launched.append(frame_language.text('forge.workers.112', v0=f"{node['id']}", v2=f'{unit}'))
            ready = forge_swarm.ready_nodes(current)
            by_id = {n["id"]: n for n in current.get("nodes", [])}
            for node in ready:
                reserved = str(node.get("reserved_agent_id") or "") or _id("agent")
                node.update(reserved_agent_id=reserved, agent_id=reserved, status="starting",
                            dependency_results={dep: by_id[dep].get("accepted_sha256") or ""
                                                for dep in node.get("deps", [])})
            if json.dumps(current, sort_keys=True) != before:
                forge_swarm.save(directory, current)
        # agent() takes the non-reentrant task lock itself and validates this
        # reservation/dependency binding again. Never save `current` after unlock.
        for node in ready:
            reserved = node["agent_id"]
            out = agent(task_id, "spawn", brief=node["brief"], role=node["role"],
                        model=node.get('model') or '',
                        node_id=node["id"], owns=node.get("owns") or [], agent_id=reserved,
                        phase=node.get("phase") or "", success_criteria=node.get("success_criteria") or [],
                        previous_unit_id=node.get("previous_unit_id") or "")
            with _mutation_lock(task_id):
                live = forge_swarm.load(directory)
                selected = next((n for n in live.get("nodes", []) if n["id"] == node["id"]), {})
                if selected.get("mesh_cancel") or selected.get("agent_id") != reserved:
                    continue  # another transaction owns the new logical attempt
                unit = _unit_dir(task_id, "agents", reserved)
                req = _read_json(unit / "request.json", {}) or {}
                if not unit.is_dir() or req.get("node_id") != node["id"]:
                    # A prerequisite can be withdrawn between reservation and launch.
                    # No request was published: allow a later accepted revision to wake it.
                    blocked = forge_swarm.dependency_reason(selected, {n['id']: n for n in live['nodes']})
                    if (blocked or isinstance(out, _DeferredSpawn)) and not req:
                        selected.update(status='pending', agent_id='', queued_reason=blocked or str(out), dependency_results={})
                        selected.pop('error', None)
                    else:
                        selected.update(status='admission_failed', agent_id='', error=out[:1000])
                    forge_swarm.save(directory, live)
                    continue
                launched.append(f"{node['id']}→{reserved}")
                if node.get("owns"):
                    forge_swarm.signal(directory, node_id=node["id"], agent_id=reserved,
                                       kind="claim", message=frame_language.text('forge.workers.113'), files=node["owns"])
        with _mutation_lock(task_id):
            current = forge_swarm.refresh(directory, agent_state)
        _event(task_id, "swarm_tick", summary=", ".join(launched) or "no ready nodes")
        return forge_swarm.summary(current, forge_swarm.mailbox(directory, 40))
    with _mutation_lock(task_id):
        current = forge_swarm.refresh(directory, agent_state)
    if not current:
        return frame_language.text('forge.workers.114')
    if action == "status":
        return forge_swarm.summary(current, forge_swarm.mailbox(directory, 40))
    if action == "mailbox":
        return json.dumps(forge_swarm.mailbox(directory, 200), ensure_ascii=False, indent=2)
    if action == "compare":
        rows = []
        for node in current.get("nodes") or []:
            aid = str(node.get("agent_id") or "")
            result = _read_json(_unit_dir(task_id, "agents", aid) / "result.json", {}) if aid else {}
            rows.append({"node": node.get("id"), "status": node.get("status"),
                         "agent_id": aid, "role": node.get("role"), "brief": node.get("brief"),
                         "result_sha256": _result_identity(_unit_dir(task_id, "agents", aid) / "result.json")
                         if aid else "",
                         "dispositions": ([r["dispositions"] for r in _worker_tree(task_id)
                                           if r["id"] == aid] or [[]])[0],
                         "result": result.get("result", ""), "tool_calls": result.get("tool_calls"),
                         "diff_tail": result.get("diff_tail", "")})
        return _cap(json.dumps(rows, ensure_ascii=False, indent=2), 40000)
    return "action: cast | plan | start | tick | status | signal | mailbox | compare | rework | checkpoint | spawn | send | cancel | view"


def learn(task_id: str, action: str = "recall", query: str = "", lesson: str = "",
          regression: str = "") -> str:
    task, root, err = _task_root(task_id)
    if err:
        return err
    assert task is not None and root is not None
    action = str(action or "recall").strip().lower()
    if action == "recall":
        return forge_learning.format_recall(
            forge_learning.recall(STATE_DIR, query or str(task.get("goal") or ""), root, limit=8)
        )
    if action == "record":
        changed = forge_intelligence.changed_files(root, str(task.get("base_commit") or ""))
        matrices = _units(task_id, "verifications")
        verification = matrices[0] if matrices else {}
        row = forge_learning.record(
            STATE_DIR, task=task, root=root, events=_events(task_id, 2000), changed=changed,
            verification=verification, lesson=lesson, regression=regression,
            outcome=str(task.get("status") or "active"),
        )
        _event(task_id, "lesson_recorded", lesson_id=row["id"], summary=row["lesson"][:180])
        return json.dumps(row, ensure_ascii=False, indent=2)
    return "action: recall | record"


def _unfinished_units(task_id: str, verification_rows=None) -> list[tuple[str, dict]]:
    """Local finish fence under the task lock. Readers and reservations still need the root."""
    pending = []
    for kind in ('agents', 'processes', 'verifications'):
        rows = (verification_rows if kind == 'verifications' and verification_rows is not None
                else _units(task_id, kind))
        for row in rows:
            state = row.get('status')
            if state in _LIVE_UNIT_STATES or state == 'unknown' or (kind == 'agents' and state == 'queued'):
                pending.append((kind, row))
    return pending


@frame_language.pinned
def _finish_survey(task_id: str, beat=None) -> dict:
    """Осмотр перед finish: три удалённых вызова, каждый — с ОБЪЯВЛЕННЫМ сроком молчания.

    ⚠ 26.07. finish держал `.mutation.lock` вокруг этих трёх вызовов (impact, op.list,
    diff). Один impact по /tmp сжёг на демоне ~13 минут ядра — и всё это время задача
    была заперта: её пробуждения видели «mutation lock busy» и назначали следующее,
    пять штук подряд, ~95 минут.

    ⚠ 27.07, поправка ревью к моей же правке. Первым заходом я вынес осмотр НАРУЖУ
    замка — и получил ровно ту болезнь, которую лечил, с другого конца: при занятом
    замке каждый из пяти самопробуждений сначала стрелял бы тремя RPC в уже горящий
    демон, а потом упирался в тот же замок (проверено пробой: до отказа оплачены
    inspect.impact, op.list, inspect.diff; до правки не уходило НИЧЕГО). Настоящая
    причина лок-аута была не в месте осмотра, а в том, что замок переживал и смерть
    держателя, и его молчание — это вылечено выше. Поэтому осмотр вернулся под замок,
    но каждый его вызов теперь бьётся заранее объявленным лизингом: повисший на демоне
    поток перестанет быть «работающим» через один законный ярус ожидания, а не через
    вечность, и ждущий получит задачу.

    Третье, что здесь чинится: «не знаю» перестаёт выглядеть как факт. Молчание демона
    читалось как «изменений нет» и «активных операций на хосте нет» — и задача
    терминализовалась вслепую при живом op.run."""
    task, root, err = _task_root(task_id)
    if err:
        return {"error": err}
    assert task is not None and root is not None
    beat = beat if callable(beat) else (lambda lease_sec=0.0: None)
    lease = _remote_step_lease(task)
    remote = _remote_client(task)
    notes: list[str] = []
    changed: list[str] = []
    if remote is not None:
        # impact на демоне разбирает дерево целиком. Когда у корня нет git, ответ пуст
        # ПО ПОСТРОЕНИЮ (forge_intelligence.changed_files: git-root нет → []), и платить
        # за пустоту минутами ядра незачем. Гейт именно по git-root, не по base.
        if not str(task.get("source_git") or ""):
            notes.append(frame_language.text('forge.finish.1'))
        else:
            beat(lease)                      # impact — самый долгий из трёх, до 13 минут
            with _remote_observations(task):
                impact_text = remote.workspace_inspect(
                    str(root), "impact", base=str(task.get("base_commit") or ""))
            beat()
            try:
                impact = json.loads(impact_text)
            except ValueError:
                impact = None
            if isinstance(impact, dict):
                changed = list(impact.get("changed") or [])
                if impact.get("truncated"):
                    notes.append(frame_language.text('forge.finish.2', v1=f"{impact.get('truncated')}"))
            else:
                notes.append(frame_language.text('forge.finish.3', v1=f'{str(impact_text)[:200]}'))
    else:
        changed = forge_intelligence.changed_files(root, str(task.get("base_commit") or ""))
    verification_rows = _units(task_id, "verifications")
    unfinished = _unfinished_units(task_id, verification_rows)
    # 06.10, контракт в осмотре (PR oro/forge-contract-0610): сводка met/unmet/unknown
    # по verify_commands из всех терминальных матриц задачи. Advisory-информация: она
    # попадает в survey, ответ finish и урок, но НЕ блокирует закрытие (закон 3 AGENTS.md).
    contract_evidence = _contract_evidence(task, verification_rows)
    active = {'agents': 0, 'processes': 0, 'verifications': 0}
    for kind, row in unfinished:
        if row.get('status') == 'unknown':
            notes.append(frame_language.text('forge.finish.4', v1=f"{row.get('id')}", v3=f"{row.get('liveness') or frame_language.text('forge.finish.5')}"))
        else:
            active[kind] += 1
    active_remote_ops = []
    remote_ops_unknown = False
    unresolved_host_ops = False
    if task.get("scope") == "host":
        beat(lease)
        op_result = serverd_client.call(
            "op.list", {"root_value": str(root), "limit": 100, "live_only": True})
        beat()
        if not op_result.get("ok"):
            # ⚠ Раньше здесь читалось `op_result.get("operations") or []` без проверки ok:
            # таймаут демона выглядел как «активных операций на хосте нет», и задача
            # терминализовалась вслепую поверх живого op.run.
            why = " ".join(str(op_result.get(k) or "") for k in ("code", "error")).strip()
            notes.append(frame_language.text('forge.finish.6', v1=f'{why}'))
        else:
            # `op.list` упорядочен по времени и ограничен сверху. Поэтому сто новых
            # terminal-записей могут вытеснить из ответа старую, всё ещё running
            # операцию. Пустота среди ПОКАЗАННЫХ строк в усечённом ответе ничего не
            # доказывает о непоказанном хвосте.
            shown = op_result.get("shown")
            matched = op_result.get("matched")
            note = str(op_result.get("note") or "")
            try:
                count_truncated = (shown is not None and matched is not None
                                   and int(shown) < int(matched))
            except (TypeError, ValueError):
                count_truncated = False
            note_key = note.casefold()
            note_truncated = any(marker in note_key for marker in
                                 ("truncat", "усеч", "не полн", "неполный"))
            if count_truncated or note_truncated:
                remote_ops_unknown = True
                detail = (f"shown={shown}, matched={matched}"
                          if shown is not None or matched is not None else frame_language.text('forge.finish.11'))
                notes.append(frame_language.text('forge.finish.12', v1=f'{detail}', v2=f"{('; ' + note if note else '')}"))
        operation_rows_value = op_result.get("operations")
        operation_rows = operation_rows_value if isinstance(operation_rows_value, list) else []
        malformed_rows = [row for row in operation_rows if not isinstance(row, dict)]
        if op_result.get("ok") and (not isinstance(operation_rows_value, list) or malformed_rows):
            remote_ops_unknown = True
            if not isinstance(operation_rows_value, list):
                detail = frame_language.text('forge.finish.13', v1=f'{type(operation_rows_value).__name__}')
            else:
                detail = frame_language.text('forge.finish.14', v1=f'{len(malformed_rows)}')
            notes.append(frame_language.text('forge.finish.15', v1=f'{detail}'))
        # live_only retains unproven exits, including operations without a local
        # Forge unit. They aren't known running, nor is the list itself incomplete.
        import forge_remote_run
        for row in operation_rows:
            if not isinstance(row, dict):
                continue
            status = row.get('status')
            if isinstance(status, str) and status in forge_remote_run.ACTIVE:
                active_remote_ops.append(row)
            elif status in ('done', 'failed', 'stopped', 'timed_out', 'finished'):
                continue  # older brokers can return terminal history
            elif status == 'error' and row.get('id') and forge_remote_run.tree_settled(row, row['id']):
                continue
            else:
                unresolved_host_ops = True
                notes.append(frame_language.text('forge.finish.4', v1=f"{row.get('id')} ({status})",
                                                 v3=frame_language.text('forge.finish.5')))
    elif task.get("scope") == "windows":
        beat(lease)
        with _remote_observations(task):
            op_result = body_client.call("process.list", {"root": str(root)})
        beat()
        if not op_result.get("ok"):
            why = " ".join(str(op_result.get(k) or "") for k in ("code", "error")).strip()
            notes.append(frame_language.text('forge.finish.16', v1=f'{why}'))
        active_remote_ops = [row for row in op_result.get("operations") or []
                             if row.get("status") in {"admitted", "starting", "running", "cancelling"}]
    survey: dict[str, Any] = {
        "changed": changed, "notes": notes,
        "verification_before": verification_rows[0] if verification_rows else {},
    }
    if contract_evidence:
        survey["contract"] = contract_evidence
    if unfinished or active_remote_ops or remote_ops_unknown or unresolved_host_ops:
        survey["blocked"] = (
            frame_language.text('forge.finish.17', v1=active['agents'], v3=active['processes'] + len(active_remote_ops),
                                v5=active['verifications'])
            + (frame_language.text('forge.finish.18') if remote_ops_unknown else "")
            + ("\n" + "\n".join(notes) if notes else ""))
        return survey
    git_before = _git_root(root) if remote is None else None
    if remote is not None:
        beat(lease)
        with _remote_observations(task):
            survey["stat_before"] = remote.workspace_inspect(
                str(root), "diff", base=str(task.get("base_commit") or ""))
        beat()
    else:
        survey["stat_before"] = (_git_text(git_before, "diff", "--stat",
                                           str(task.get("base_commit") or "HEAD"))
                                 if git_before else "")
    return survey


def _reviewer_receipt(task_id: str, review_id: str = "") -> tuple[str, str]:
    """Return display text and the exact frozen review receipt owned by this task."""
    selected = str(review_id or "").strip()
    try:
        import forge_review
        if not selected:
            rows = forge_review.reviews(task_id).get("reviews", [])
            selected = next((str(row.get("id") or "") for row in rows
                             if row.get("kind") == "review"), "")
        if not selected:
            return "", ""
        value = forge_review.status(task_id, selected)
        verdict = str(value.get("verdict") or "insufficient").upper()
        note = (f"Forge review {selected}: VERDICT: {verdict}; "
                f"subject={value.get('subject_sha256')}; "
                f"eligibility={value.get('current_eligibility')}")
        return note, selected
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return "", selected

_activity_hint: tuple[Path, str] | None = None

def _task_has_activity(directory: str, task_id: str) -> bool:
    # A full miss can touch thousands of cards. Check both file types and read
    # each regular file directly, without creating a Path or text stream per card.
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return False
        path = os.path.join(directory, "task.json")
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        with open(path, "rb", buffering=0) as source:
            task = json.loads(source.read().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return (isinstance(task, dict) and task.get("id") == task_id
            and task.get("status") in ("active", "submitted", "lost"))

def has_activity() -> bool:
    """STATE needs a flag. Child counts only exist for already-active tasks."""
    global _activity_hint
    base, hint = TASKS_DIR, _activity_hint
    tried = hint[1] if hint and hint[0] == base else None
    if tried and _task_has_activity(os.path.join(base, tried), tried):
        return True
    if base.is_dir():
        with os.scandir(base) as entries:
            for entry in entries:
                if entry.name != tried and _task_has_activity(entry.path, entry.name):
                    _activity_hint = (base, entry.name)
                    return True
    return bool(_state_upstream_line())

def _state_upstream_line() -> str:
    try:
        return upstream_line()
    except Exception:
        log.debug("upstream_line упал", exc_info=True)
        return ""

def _finish_status(task):
    operation = task.get('finish_pending') or task.get('last_finish')
    if not operation:
        return []
    try:
        receipt = forge_finish.lookup(task, 'finish_operations', operation)
        if receipt and receipt['forge_task_id'] == task['id']:
            return [json.dumps({k: v for k, v in receipt.items() if k != 'message'}, ensure_ascii=False),
                    str(receipt.get('message') or '')[:500]]
    except (KeyError, TypeError, ValueError):
        log.warning('Forge receipt unavailable for %s', task.get('id'), exc_info=True)
    return [frame_language.text('forge.integration.unconfirmed')]


def _reviewer_evidence(task_id: str) -> str:
    """Optional adversarial critic evidence from this task, not submit authority.

    finish retains a recent done opinion if one was requested; absence is normal.
    The complete unit results stay in the task ledger even if no recent opinion
    applies to this diff. Explicit reviewer text remains possible for compatibility.

    Свежесть — юниту не больше 48ч и он done ПОСЛЕ последнего коммита worktree-ветки:
    old source evidence is not silently relabelled as a review of new bytes.
    """
    try:
        rows = _units(task_id, "agents")
    except Exception:
        return ""
    reviewers = [r for r in rows if str(r.get("role") or "") == "reviewer"]
    if not reviewers:
        return ""
    task, _root, _err = _task_root(task_id)
    branch = str((task or {}).get("branch") or "")
    latest_commit = ""
    if branch:
        git = (task or {}).get("source_git") or ""
        if git:
            latest_commit = _git_text(Path(git), "log", "-1", "--format=%cI", branch).strip()
    best = ""
    for r in reviewers:
        if str(r.get("status")) != "done":
            continue
        finished = str(r.get("finished") or "")
        if not finished:
            continue
        try:
            age_h = (time.time() - _dt.datetime.fromisoformat(finished).timestamp()) / 3600
        except ValueError:
            age_h = -1.0
        if age_h < 0 or age_h > 48:
            continue
        if latest_commit:
            try:
                if _dt.datetime.fromisoformat(finished) < _dt.datetime.fromisoformat(latest_commit):
                    continue      # вердикт старше последнего коммита — не считается
            except (ValueError, TypeError):
                pass
        result = str(r.get("result") or "").strip()
        if result:
            best = result
    return best


def _refuse_finish(task_id, operation, message):
    """Record an observed refusal without changing task status or proposal fate."""
    task = get(task_id)
    if not task or not operation['source_call_sha256']:
        return message
    row = _record_finish(task, operation, 'refused', message)
    return forge_finish.Reply(message, row)


def _record_finish(task, operation, state, message, **facts):
    """One card replacement is the linearization point for both outcome and status."""
    pending = state in {'submitting', 'checkpointing', 'merging'}
    if task.get('status') in LIVE_TASK_STATUSES and state != 'refused':
        status = {'closed': 'done', 'merged': 'done', 'already_merged': 'done',
                  'rejected': 'done', 'running': 'submitted', 'submitting': 'submitted'}.get(state, 'active')
        task.update(status=status, finished=_now() if status == 'done' else '')
    row = forge_finish.seal(operation, state, at=_now(), forge_task_id=task['id'],
                            task_status=task['status'], task_finished_at=task.get('finished', ''),
                            proposal_id=task.get('proposal_id') or '', message=message, **facts)
    task.setdefault('finish_operations', {})[operation['operation_id']] = row
    if state != 'refused' or not task.get('last_finish'):
        task['last_finish'] = operation
    if pending:
        task['finish_pending'] = operation
    elif state != 'refused':
        task.pop('finish_pending', None)
        if state != 'closed' and not task.get('proposal_fate'):
            task.update(submission_status=state, submission_result=message)
    _save_task(task)
    return row


def _record_submission(task, operation, row):
    if (not forge_finish.check(row, operation) or row.get('proposal_id') != task.get('proposal_id')
            or not forge_finish.proof(row)):
        return None
    facts = {k: row[k] for k in ('proposal_status', 'reviewed_commit', 'review_id', 'review_task_id',
                                 'target_ref', 'target_old', 'tree_sha', 'verification_id',
                                 'test_status', 'skip_tests', 'merge_sha', 'target_publication_started',
                                 'draft_outcome') if k in row}
    return _record_finish(task, operation, row['state'], row.get('message', ''),
                          submit_receipt_sha256=row['receipt_sha256'], **facts)


@contextmanager
def _finish_lock(task_id, *, recovering=True, submit=True):
    """Use the same physical custody for publication and recovery as local edits."""
    from functools import partial
    import forge_roots
    task = get(task_id) or {}
    timeout = .1 if recovering else 120
    if (task.get('cleanup') != 'git-worktree' or task.get('scope') in {'host', 'windows'}
            or not (submit or task.get('finish_pending'))):
        kwargs = {'create_task_dir': False} if recovering else {}
        with _mutation_lock(task_id, timeout=timeout, **kwargs) as beat:
            yield beat, None
        return
    # Checkpoint stages the entire checkout, even for a subdirectory task. Take
    # every path in a single transaction, not a nested shared-to-exclusive upgrade.
    keys = ('root', 'worktree_root', 'source_git')
    roots = tuple(task.get(k) for k in keys)
    with forge_roots.transaction(roots[0], STATE_DIR, .1, also=roots[1:]) as fds:
        with _task_mutation_lock(task_id, timeout, create_task_dir=False) as beat:
            locked = get(task_id) or {}
            if roots != tuple(locked.get(k) for k in keys):
                raise TimeoutError('worktree binding changed during admission')
            yield beat, partial(_run, pass_fds=fds)


def _worktree_occupied(task):
    import forge_roots
    for root in (task.get('worktree_root'), task.get('source_git')):
        if root and (reason := forge_roots.foreign_writer_reason(sys.modules[__name__], task['id'], root=root)):
            return reason
    return ''


def _recover_finish(task, run=None):
    """Under the task lock. Never reissue submit, tests, checkpoint, merge or cleanup."""
    operation = task['finish_pending']
    prior = forge_finish.lookup(task, 'finish_operations', operation)
    if (not prior or prior['forge_task_id'] != task['id']
            or prior['proposal_id'] != (task.get('proposal_id') or '')):
        return None
    if prior['state'] == 'submitting':
        # Only the owning task, still locked on its pending call, can account
        # for the gap between the Forge intent and the first ledger write.
        branch = (task['branch'] if _owns_proposal(task) and not task.get('proposal_fate')
                  and task.get('isolation') == 'proposal-worktree' else None)
        row = selfdev.recover_submission(prior['proposal_id'], operation, finish_branch=branch)
        return _record_submission(task, operation, row)
    if run and prior['state'] == 'checkpointing' and not _worktree_occupied(task):
        # This phase precedes any destination write. The inherited worktree lock
        # outlives a checkpoint Git child. Do not guess its result or clean up.
        return _record_finish(task, operation, 'blocked',
                              frame_language.text('forge.integration.checkpoint'),
                              checkpoint_outcome='unknown', publication_started=False)
    if (run and prior['state'] == 'merging' and prior['source_git'] == task.get('source_git')
            and prior['source_branch'] == task.get('source_branch') and not _worktree_occupied(task)):
        observed = forge_finish.merged(run, prior['source_git'], prior, historical=True)
        if observed:
            sha, head = observed
            return _record_finish(task, operation, 'merged', frame_language.text('forge.integration.found', sha=sha),
                                  merge_sha=sha, source=prior['source'], target_old=prior['target_old'],
                                  source_branch=prior['source_branch'], source_git=prior['source_git'],
                                  tree_sha=prior['tree_sha'], observed_head=head, historical=head != sha)
    return None


@frame_language.pinned
def operation_receipt(run_id, call_id, tool, args):
    """Run WAL reconciliation, including a nested hand's own run and child call ID."""
    try:
        if not run_id or not call_id:
            return None
        operation = forge_finish.identity(tool, dict(run_id=run_id, call_id=call_id, tool=tool, args=args))
        if tool == 'proposal' and args.get('action') == 'submit':
            row = selfdev.recover_submission(str(args['id']).strip(), operation)
        elif tool == 'coding_session' and str(args.get('action')).strip().lower() == 'finish':
            task_id = args['task_id'].strip()
            if not task_id or task_id in {'.', '..'} or Path(task_id).name != task_id:
                return None
            task = get(task_id)
            if not task or task.get('id') != task_id:
                return None
            if task.get('finish_pending') == operation:
                with _finish_lock(task_id) as (_, run):
                    task = get(task_id)
                    if not task or task.get('id') != task_id:
                        return None
                    if task.get('finish_pending') == operation:
                        _recover_finish(task, run)
            row = forge_finish.lookup(task, 'finish_operations', operation)
            if not row or row.get('forge_task_id') != task_id:
                return None
        else:
            return None
        return forge_finish.proof(row) if row else None
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError):
        log.warning('Forge receipt unavailable for %s/%s', run_id, call_id, exc_info=True)
        return None


def _prior_finish(task, operation, run=None):
    """An interrupted integration fences *new* attempts too, even with no worktree."""
    previous = forge_finish.lookup(task, 'finish_operations', operation)
    if previous and forge_finish.proof(previous):
        return forge_finish.Reply(f"{task['id']}: {previous['task_status']}\n" + previous['message'],
                                  previous)
    if task.get('finish_pending'):
        if task.get('finish_pending') != operation:
            # Attempt only recovery of the original operation, never use its
            # receipt to settle a new invocation or discharge a new action.
            state = 'recovered' if _recover_finish(task, run) else 'unknown'
            return _refuse_finish(task['id'], operation, frame_language.text('forge.integration.previous', state=state))
        else:
            _recover_finish(task, run)
    previous = forge_finish.lookup(task, 'finish_operations', operation)
    if task.get('finish_pending'):
        return forge_finish.Reply(frame_language.text('forge.integration.unconfirmed'),
                                  forge_finish.lookup(task, 'finish_operations', task['finish_pending']))
    if previous:
        return forge_finish.Reply(f"{task['id']}: {previous['task_status']}\n" + previous['message'],
                                  previous)
    if task.get('status') not in LIVE_TASK_STATUSES:
        return _refuse_finish(task['id'], operation, frame_language.text('forge.finish.42', v0=task['id'], v2=task.get('status')))
    return None


def _integrate_worktree(task, operation, title, beat, run):
    """The workspace transaction is already held; sibling worktrees share a destination."""
    task_id = task['id']
    source = task.get('source_git')
    worktree = task.get('worktree_root')
    branch = task.get('branch')
    expected = task.get('source_branch')
    def blocked(why):
        return _record_finish(task, operation, 'blocked', frame_language.text('forge.finish.22', v1=why))
    if not source or not worktree or not branch or not Path(source).is_dir():
        return blocked(frame_language.text('forge.integration.branch'))
    if run is None:
        return blocked(frame_language.text('forge.integration.busy'))
    if reason := _worktree_occupied(task):
        return blocked(reason)
    git = forge_finish.git
    try:
        if (_git_root(Path(task['root'])) != Path(worktree).resolve()
                or _git_root(Path(source)) != Path(source).resolve()
                or forge_finish.value(run, worktree, 'symbolic-ref', 'HEAD') != 'refs/heads/' + branch):
            return blocked(frame_language.text('forge.integration.branch'))
        old = forge_finish.destination(run, source, expected)
        if not git(run, source, 'rev-parse', '--verify', '-q', 'MERGE_HEAD').returncode:
            return blocked(frame_language.text('forge.integration.branch'))
    except ValueError as error:
        return blocked(str(error))
    beat(240)
    _record_finish(task, operation, 'checkpointing', frame_language.text('forge.integration.checkpoint'))
    cp = _checkpoint_unlocked(task_id, title or f"forge: {task.get('goal') or task_id}", _run_git=run)
    if not isinstance(cp, CheckpointReply) or cp.checkpoint_status not in {'committed', 'unchanged'}:
        return blocked(str(cp))
    try:
        tip = forge_finish.oid(run, worktree)
        if tip != cp.sha or forge_finish.destination(run, worktree, branch) != tip:
            return blocked(frame_language.text('forge.integration.branch'))
        if (forge_finish.oid(run, source, 'refs/heads/' + branch) != tip
                or forge_finish.destination(run, source, expected) != old):
            return blocked(frame_language.text('forge.integration.branch'))
    except ValueError as error:
        return blocked(str(error))
    facts = dict(source=tip, target_old=old, source_branch=expected, source_git=source)
    included = git(run, source, 'merge-base', '--is-ancestor', tip, old)
    if included.returncode not in (0, 1):
        return blocked(frame_language.text('forge.integration.branch'))
    sha = old
    if included.returncode:
        beat(240)
        try:
            tree = forge_finish.merge_tree(run, source, old, tip)
            paths = git(run, source, 'diff-tree', '--no-ext-diff', '--no-textconv', '-r',
                        '--no-commit-id', '--name-only', '-z', '--no-renames', '--diff-filter=A', old, tree)
            if paths.returncode or not forge_finish.added_paths_clear(Path(source), paths.stdout):
                return blocked(frame_language.text('forge.integration.occupied'))
            if forge_finish.destination(run, source, expected) != old:
                return blocked(frame_language.text('forge.integration.branch'))
        except ValueError as error:
            return blocked(str(error))
        facts['tree_sha'] = tree
        intent = _record_finish(task, operation, 'merging', frame_language.text('forge.integration.unconfirmed'), **facts)
        message = title or f"forge {task_id}: {task.get('goal')}"
        marker = 'Forge-Operation: ' + operation['operation_id']
        result = git(run, source, '-c', 'user.name=Praxis', '-c', 'user.email=praxis@local',
                     'merge', '--no-ff', '--no-overwrite-ignore', '--no-autostash',
                     '-m', message + '\n\n' + marker, tip, timeout=120)
        if result.returncode:
            # Never abort a pre-existing or different merge; an unverified
            # failure keeps the intent instead of licensing a second merge.
            if (forge_finish.oid(run, source) == old and
                    git(run, source, 'rev-parse', '--verify', 'MERGE_HEAD').stdout.strip() == tip):
                git(run, source, 'merge', '--abort')
            if forge_finish.destination(run, source, expected) == old:
                return blocked((result.stderr or result.stdout)[:2000])
            return intent
        observed = forge_finish.merged(run, source, intent)
        if not observed:
            return intent
        sha, _ = observed
    text = frame_language.text('forge.integration.integrated', branch=expected, sha=sha)
    # Never destroy the only source of evidence before committing the result.
    receipt = _record_finish(task, operation, 'merged' if included.returncode else 'already_merged',
                             text, merge_sha=sha, **facts)
    beat(180)
    try:
        # Even clean worktrees may contain ignored, uncommitted files. Do not
        # instruct Git to destroy such a directory, or force-delete a branch.
        ignored = git(run, worktree, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z')
        if (not ignored.returncode and not ignored.stdout
                and forge_finish.destination(run, worktree, branch) == tip
                and not git(run, source, 'worktree', 'remove', worktree, timeout=60).returncode
                and forge_finish.oid(run, source, 'refs/heads/' + branch) == tip):
            git(run, source, 'branch', '-d', branch)
    except (OSError, ValueError, subprocess.SubprocessError):
        log.warning('Forge cleanup unconfirmed for %s', task_id, exc_info=True)
    return receipt


@frame_language.pinned
def _finish_unlocked(task_id: str, title: str = "", review: str = "", checked: str = "",
                     submit: bool = True, survey: dict | None = None, beat=None,
                     reviewer: str = "", review_id: str = "", skip_tests: bool = False, *,
                     _operation=None, _integration_run=None) -> str:
    if _operation is None:
        # Direct internal callers still need the same custody as a tool call.
        with _finish_lock(task_id, recovering=False, submit=submit) as (pulse, run):
            return _finish_unlocked(task_id, title, review, checked, submit, survey, beat or pulse,
                                    reviewer, review_id, skip_tests,
                                    _operation=forge_finish.identity('coding_session', None),
                                    _integration_run=run)
    operation = _operation
    task = get(task_id)
    if task and (prior := _prior_finish(task, operation, _integration_run)) is not None:
        return prior
    task, root, err = _task_root(task_id)
    if err:
        return _refuse_finish(task_id, operation, err)
    assert task is not None and root is not None
    remote = _remote_client(task)
    beat = beat if callable(beat) else (lambda lease_sec=0.0: None)
    custody=_admission_reason(task_id) or _shared_writer_reason(task_id,'')
    if custody:return _refuse_finish(task_id, operation, frame_language.text('forge.finish.19') + custody)
    if survey is None:                       # прямой вызов (тест/внутренний путь)
        survey = _finish_survey(task_id, beat=beat)
        if survey.get("error"):
            return str(survey["error"])
        if survey.get("blocked"):
            return str(survey["blocked"])
    changed_before = list(survey.get("changed") or [])
    verification_before = survey.get("verification_before") or {}
    contract = survey.get("contract") or {}      # 06.10: сводка контракта из осмотра
    unknowns = [str(n) for n in (survey.get("notes") or [])]
    stat_before = str(survey.get("stat_before") or "")
    task = get(task_id)  # admission may have migrated a legacy task
    task.update(review=str(review or '').strip(), checked=str(checked or '').strip(), finish_unknowns=unknowns)
    submission = ""
    receipt = None
    if remote is not None:
        submission = frame_language.text('forge.finish.20', v0=task.get('scope'))
    elif submit and task.get("proposal_id"):
        if not str(review or "").strip():
            return _refuse_finish(task_id, operation, frame_language.text('forge.finish.21'))
        # The frozen Forge receipt is authority; reviewer text is display evidence only.
        receipt_evidence, selected_review_id = _reviewer_receipt(task_id, review_id)
        reviewer_evidence = str(reviewer or "").strip() or receipt_evidence
        reviewer_evidence = str(reviewer or "").strip() or receipt_evidence
        # submit rechecks Git, review and any existing test receipt. It never
        beat(_submit_lease())
        _record_finish(task, operation, 'submitting', frame_language.text('forge.integration.unconfirmed'),
                       review_id=selected_review_id, skip_tests=skip_tests)
        submission = selfdev.submit(str(task["proposal_id"]), title or task.get("goal") or task_id,
                                    why=task.get("goal") or "", review=review, checked=checked,
                                    reviewer=reviewer_evidence, review_task_id=task_id,
                                    review_id=selected_review_id, skip_tests=skip_tests,
                                    _operation=operation)
        beat()
        receipt = _record_submission(task, operation, getattr(submission, 'receipt', None))
        if not receipt:
            return forge_finish.Reply(frame_language.text('forge.integration.unconfirmed') + '\n' + str(submission),
                                      forge_finish.lookup(task, 'finish_operations', operation))
    elif submit and task.get('cleanup') == 'git-worktree':
        receipt = _integrate_worktree(task, operation, title, beat, _integration_run)
        submission = receipt['message']
        if receipt['state'] not in {'merged', 'already_merged'}:
            return forge_finish.Reply(submission, receipt)
        try:
            # Манифест рельсов не должен стареть от дневных мержей: уже третий раз
            # номер строки судьи в soul/rails.md гниёт (16855→16999→17008→17011),
            # потому что мерж сдвигает agent.py, а файл чинит только ночной сон.
            # Тяжёлые билдеры значений (свидетели манифеста) читают исходник
            # с диска по mtime; живой agent в этом процессе для них только плюс
            # (_live), не подмена. sync_md пишет только при расхождении.
            import rails
            if rails.sync_md():
                _event(task_id, "rails_manifest_synced",
                       summary=frame_language.text('forge.finish.29'))
        except Exception:
            pass  # манифест — зеркало, а не рельс: отказ синка не отменяет мерж
    if receipt is None:
        receipt = _record_finish(task, operation, 'closed', submission)
    new_status = task['status']
    kind = {'done': 'task_finished', 'submitted': 'task_submitted'}.get(new_status, 'task_submit_blocked')
    _event(task_id, kind, summary=title or task.get('goal'), checked=checked, submission=submission[:1000],
           unknowns=unknowns, operation_id=operation['operation_id'], outcome=receipt['state'])
    lesson_note = ""
    try:
        evidence_lesson = ""
        if task.get("scope") == "windows":
            evidence = computer_memory.task_summary(task_id)
            capabilities = ", ".join(sorted(evidence.get("capabilities") or {})) or "none"
            evidence_lesson = (
                frame_language.text('forge.finish.30', v1=f"{evidence.get('map')}", v3=f"{evidence.get('observations', 0)}", v5=f'{capabilities}')
            )
        if unknowns:
            # урок не имеет права выглядеть полнее, чем были данные
            evidence_lesson = (evidence_lesson + frame_language.text('forge.finish.31')
                               + "; ".join(unknowns)).strip()
        lesson_row = forge_learning.record(
            STATE_DIR, task=task, root=root, events=_events(task_id, 2000),
            changed=changed_before, verification=verification_before,
            lesson=evidence_lesson, regression=str(checked or ""), outcome=new_status,
            contract=contract,
        )
        _event(task_id, "lesson_recorded", lesson_id=lesson_row["id"],
               summary=lesson_row["lesson"][:180])
        lesson_note = frame_language.text('forge.finish.32', v1=f"{lesson_row['id']}", v3=f"{lesson_row['lesson']}")
    except Exception as exc:
        lesson_note = frame_language.text('forge.finish.33', v1=f'{type(exc).__name__}', v3=f'{exc}')
    evidence_note = ""
    if task.get("scope") == "windows" and new_status == "done":
        try:
            episode = computer_memory.finish_task(
                task, outcome=new_status, checked=str(checked or ""), review=str(review or ""),
            )
            evidence_note = (f"computer evidence: {episode.get('map')} · "
                             f"observations={episode.get('observations', 0)} · "
                             f"artifacts={len(episode.get('artifacts') or [])} · "
                             f"life={episode.get('life_event_id') or 'not-promoted'}")
        except Exception as exc:
            evidence_note = frame_language.text('forge.finish.35', v1=f'{type(exc).__name__}', v3=f'{exc}')
    contract_note = ""
    if contract:
        # Контракт — advisory-расписка: исход честно назван, finish не блокирован (закон 3).
        # Вердикт — из единого источника (forge_learning.contract_status), как в уроке.
        verify = contract.get("verify") or {}
        contract_note = (frame_language.text('forge.finish.36', v1=f'{forge_learning.format_contract_status(forge_learning.contract_status(contract))}', v3=f"{verify.get('met', 0)}", v5=f"{verify.get('unmet', 0)}", v7=f"{verify.get('unknown', 0)}"))
    return forge_finish.Reply(_cap("\n".join([
        f"{task_id}: {new_status}",
        frame_language.text('forge.finish.37', v1=f"{stat_before.strip() or frame_language.text('forge.finish.38')}"),
        frame_language.text('forge.finish.39', v1=f"{checked or frame_language.text('forge.finish.40')}"),
        contract_note,
        (frame_language.text('forge.finish.41') + "; ".join(unknowns)) if unknowns else "",
        lesson_note,
        evidence_note,
        submission,
    ]).strip(), 16000), receipt)


def _finish_blocker(task_id):
    """Under the same Forge lock for coding_session(finish) and direct proposal decisions."""
    return _admission_reason(task_id) or _shared_writer_reason(task_id, '') or _pending_swarm_work(task_id)


def _pending_swarm_work(task_id):
    """Also applies to recovery: a dependency may have no physical agent yet."""
    plan = forge_swarm.load(_task_dir(task_id))
    unfinished = [n['id'] for n in plan.get('nodes', []) if not n.get('mesh_cancel') and (
        (not n.get('agent_id') and n.get('status') in ('pending','admission_failed','blocked_identity','starting'))
        or (n.get('agent_id') and not (_unit_dir(task_id, 'agents', n['agent_id']) / 'request.json').is_file()))]
    if plan.get('started') and (unfinished or forge_mesh.pending_stops(plan)):
        return frame_language.text('forge.integration.swarm', nodes=','.join(unfinished))
    return ''


@frame_language.pinned
def finish(task_id: str, title: str = "", review: str = "", checked: str = "",
           submit: bool = True, reviewer: str = "", review_id: str = "",
           skip_tests: bool = False, *, _execution=None) -> str:
    operation = forge_finish.identity('coding_session', _execution)
    acquired = False
    try:
        # Замок берётся ПЕРВЫМ и только потом идут удалённые вызовы осмотра. Иначе
        # (проверено пробой) занятый замок всё равно отказывает, но три RPC в демон
        # уже оплачены — а 26.07 таких заходов по одной задаче было пять подряд, и
        # демон в этот момент как раз горел. Держать осмотр под замком стало можно
        # потому, что замок больше не переживает ни смерть держателя, ни его молчание;
        # долгие шаги осмотра объявляются лизингом внутри _finish_survey.
        with _finish_lock(task_id, recovering=False, submit=submit) as (beat, run):
            acquired = True
            task = get(task_id)
            if task and task.get('id') != task_id:
                return frame_language.text('forge.integration.identity')
            if task and (prior := _prior_finish(task, operation, run)) is not None:
                return prior
            blocker = _finish_blocker(task_id)
            if blocker:
                return _refuse_finish(task_id, operation, frame_language.text('forge.finish.43') + blocker)
            survey = _finish_survey(task_id, beat=beat)
            if survey.get("error"):
                return _refuse_finish(task_id, operation, str(survey['error']))
            if survey.get("blocked"):
                # Блокировка сохраняет задачу active, но доказательство неполноты не должно
                # жить только в одноразовом ответе finish. Иначе следующий исследователь
                # увидит active без причины, почему закрытие было отвергнуто.
                task, _root, _err = _task_root(task_id)
                if task is not None:
                    task["finish_unknowns"] = [str(n) for n in (survey.get("notes") or [])]
                    _save_task(task)
                return _refuse_finish(task_id, operation, str(survey['blocked']))
            beat()          # осмотр кончился — дальше снова мерится тишина, не работа
            return _finish_unlocked(task_id, title=title, review=review, checked=checked,
                                    submit=submit, survey=survey, beat=beat, reviewer=reviewer,
                                    review_id=review_id, skip_tests=skip_tests, _operation=operation,
                                    _integration_run=run)
    except TimeoutError as exc:
        message = frame_language.text('forge.finish.44', v1=str(exc))
        if acquired:
            if operation['source_call_sha256']:
                raise  # Timeout after admission may have observable effects.
            return message
        # A busy destination need not prevent recording an exact refusal in
        # our separate card. Never replace another call or an uncertain result.
        if (get(task_id) or {}).get('cleanup') == 'git-worktree':
            try:
                with _mutation_lock(task_id, timeout=.1, create_task_dir=False):
                    task = get(task_id)
                    if task and task.get('id') == task_id:
                        prior = forge_finish.lookup(task, 'finish_operations', operation)
                        if not prior:
                            return _refuse_finish(task_id, operation, message)
                        return forge_finish.Reply(prior['message'], prior)
            except TimeoutError:
                pass  # the worktree itself is occupied; no card-write authority
        return message


@frame_language.pinned
def abandon(task_id: str, reason: str = "", checked: str = "") -> str:
    with _mutation_lock(task_id):
        return _abandon_unlocked(task_id, reason, checked)


@frame_language.pinned
def _abandon_unlocked(task_id: str, reason: str = "", checked: str = "") -> str:
    """Закрыть запись задачи, ничего не интегрируя и ничего не восстанавливая.

    ⚠ 28.07. До этой правки закрыть задачу с недостижимым корнем было НЕЧЕМ. `finish`
    упирался в `_task_root` ещё в осмотре и возвращал одну строку про корень; `reconcile_run`
    отвечал `RunNotFound`, потому что id задачи — не id прогона. Праксис 17:02 честно
    попробовала оба пути, оба отказали, и она закрыла задачу словами в дневнике — реестр
    остался с «active»/«lost» навсегда. Отсутствие выхода из тупика — это тоже ограничение,
    и оно было молчаливым.

    Это НЕ мягкий finish: ветка и worktree не трогаются (их может не быть вовсе), диффы не
    собираются, урок пишется как отказ. Оставленная задача остаётся читаемой: `abandoned`
    отличимо и от `done`, и от `lost`, потому что `lost` ставит жнец, а `abandoned` — она."""
    task = get(task_id)
    if not task:
        return frame_language.text('forge.finish.45', v1=f'{task_id}')
    reason = str(reason or "").strip()
    if not reason:
        return (frame_language.text('forge.finish.46'))
    if task.get("status") in {"done", "abandoned"}:
        return frame_language.text('forge.finish.47', v0=f'{task_id}', v2=f"{task.get('status')}")
    if task.get('finish_pending'):
        return frame_language.text('forge.integration.unconfirmed')
    _, root, root_err = _task_root(task_id)
    previous = str(task.get("status") or "")
    task["status"] = "abandoned"
    task["finished"] = _now()
    task["updated"] = _now()
    task["review"] = reason
    task["checked"] = str(checked or "").strip()
    task["abandoned_from"] = previous
    task["abandon_root_state"] = root_err or (frame_language.text('forge.finish.48', v1=f'{root}') if root else "")
    _save_task(task)
    _event(task_id, "task_abandoned", reason=reason[:1000], checked=str(checked or "")[:1000],
           previous_status=previous, root_state=task["abandon_root_state"][:500])
    try:
        forge_learning.record(
            STATE_DIR, task=task, root=root or Path(str(task.get("root") or ".")),
            events=_events(task_id, 500), changed=[], verification="",
            lesson=(frame_language.text('forge.finish.49', v1=f'{reason}')
                    + (frame_language.text('forge.finish.50', v1=f"{task['abandon_root_state']}")
                       if task["abandon_root_state"] else "")),
            regression=str(checked or ""), outcome="abandoned")
    except Exception:
        pass          # урок — приложение к закрытию, а не условие его законности
    tail = frame_language.text('forge.finish.51', v1=f"{task['abandon_root_state']}") if task["abandon_root_state"] else ""
    return (frame_language.text('forge.finish.52', v0=f'{task_id}', v2=f"{previous or frame_language.text('forge.finish.53')}", v4=f'{tail}'))


@frame_language.pinned
def state_line() -> str:
    """Short factual line for Praxis STATE; no model and no cached guesses."""
    tasks = []
    if TASKS_DIR.is_dir():
        for path in TASKS_DIR.glob("*/task.json"):
            task = _read_json(path)
            if isinstance(task, dict):
                tasks.append(task)
    active = [t for t in tasks if t.get("status") in {"active", "submitted"}]
    agents: list[dict] = []
    jobs: list[dict] = []
    for task in active:
        agents += _units(task["id"], "agents")
        jobs += _units(task["id"], "processes")
    arun = sum(1 for x in agents if x.get("status") == "running")
    adone = sum(1 for x in agents if x.get("status") == "done")
    aunknown = sum(1 for x in agents + jobs if x.get("status") == "unknown")
    prun = sum(1 for x in jobs if x.get("status") == "running")
    lost = [t for t in tasks if t.get("status") == "lost"]
    # Чужой репозиторий попадает сюда, только когда есть НЕОТДАННЫЙ факт: сдвиг, о
    # котором ей ещё не сказали, или слепота наблюдения. Постоянная строка сделала бы
    # forge «активным» в её блоке состояния навсегда — это была бы уже неправда.
    upstream = ""
    try:
        upstream = upstream_line()
    except Exception:
        log.debug("upstream_line упал", exc_info=True)
    if not active and not lost and not arun and not adone and not prun:
        return upstream
    line = (frame_language.text('forge.overview.37', v1=f'{len(active)}', v3=f'{arun}', v5=f'{adone}', v7=f'{prun}'))
    if upstream:
        line += "; " + upstream
    if aunknown:
        # «unknown» в блоке состояния — не шум, а разница между «работает» и
        # «номер занят, доказать нечем» (легаси-юниты без метки рождения).
        line += frame_language.text('forge.overview.38', v1=f'{aunknown}')
    if lost:
        line += (frame_language.text('forge.overview.39', v1=f'{len(lost)}', v3=f"{', '.join((str(t.get('id')) for t in lost[:3]))}"))
    return line
