# -*- coding: utf-8 -*-
"""Кто живёт в этой установке: список агентов и правила его чтения.

До 11.09 правило было одно и незаписанное: установка = папка = агент. Оно жило
россыпью — оболочка брала `helene.json` рядом с exe, служба брала его же через
`--config`, раннер резолвил пути от папки конфига. Нигде не было слова «агент
здесь один», поэтому и не было места, куда добавить второго.

Теперь правило названо и записано ЗДЕСЬ, а Rust повторяет его в
`common/agents.rs` (сверка — `tests/roster-cases.json`, его читают оба стенда):

    <реестр>/helene.json              — первый агент, id `main`
    <реестр>/agents/<id>/helene.json  — каждый следующий, id = имя папки

У распакованной 4.0 реестр живёт в ~/Helene/desktop, файлы программы — в
выбранной распаковке. Для старых установок и сервера реестр остаётся на месте.

⚠ Почему у второго агента ПОЛНЫЙ конфиг, а не «наследование от корневого».
Наследование заставляет держать две базы для относительных путей: `runtime/`
и `app/` считались бы от установки, а `data` — от папки агента. Один такой
разъезд уже стоил нам дня (`layout.py`): относительный путь, посчитанный не от
той папки, не падает, а МОЛЧА указывает в пустоту. Здесь база одна и та же для
всех относительных путей внутри файла — папка самого файла. В 4.0 пути к
коду абсолютные, обновляются из запускаемой распаковки, не наоборот.

⚠ Порт у каждого агента свой, и это не косметика: порт — это труба окна, и на
неё же смотрит замок «чужая установка» в оболочке. Два агента на одном порту
означали бы, что окно второго показывает переписку первого. Поэтому столкновение
портов здесь не «поправится само», а называется словами и снимает агента с
подъёма (`conflict`), оставляя его в списке видимым.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import errno
import stat
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
if not __package__:
    # agents_cli.py also imports this module directly, outside the package.
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from localharness.windows_paths import Path
from localharness import desktop_layout, portable_profile

# Константы продукта — как везде в дереве: объявлены здесь, сверены с
# `ui-kit/contract.json` стендом `tests/t_contract.py`. Читать контракт в
# рантайме нельзя: в поставке `ui-kit/` нет, там живёт только `app/`.
ROSTER_DIR = "agents"               # как в ui-kit/contract.json (tests/t_contract.py)
BASE_ID = "main"                    # id корневого агента — там же
SEED_NAME = "soul-seed.md"          # сид души: рядом с конфигом, до первого старта
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
DESK_PORT = 8094                    # порт канала по умолчанию — там же
BODY_PORT = 9480                    # порт моста тела — там же
CONFIG_NAME = "helene.json"         # имя файла настроек — там же
COMPUTER_SCOPES: tuple[str, ...] = ("computer.read", "computer.files",
                                    "computer.process", "computer.apps")
#: Питон поставки, когда в корневом конфиге ключа `python` нет. Правило одно на
#: две головы (вторая — оболочка, `shell/src/main.rs`): Windows —
#: `runtime/python.exe` (embedded CPython), иначе — `runtime/bin/python3`
#: (python-build-standalone). Явный `python` в конфиге сильнее умолчания;
#: относительный путь считается от папки конфига.
DEFAULT_PYTHON = "runtime/python.exe" if os.name == "nt" else "runtime/bin/python3"


@dataclass
class Agent:
    """Один агент установки. `dir` — папка его конфига, `tree` — папка данных."""

    id: str
    name: str
    dir: Path
    config: Path
    tree: Path
    port: int
    enabled: bool = True
    base: bool = False
    #: Порт занят другим агентом этой же установки — поднимать нельзя, сказать надо.
    conflict: str = ""

    def as_dict(self) -> dict:
        """Снимок для окна и стендов. Пути — строками, чтобы JSON был плоским."""
        return {
            "id": self.id,
            "name": self.name,
            "dir": str(self.dir),
            "config": str(self.config),
            "tree": str(self.tree),
            "port": self.port,
            "enabled": self.enabled,
            "base": self.base,
            "conflict": self.conflict,
        }


def read_config(path: Path) -> dict:
    """Конфиг агента; нечитаемый или не-объект — пусто, а не исключение.

    Список агентов обязан строиться и при битом файле у одного из них: иначе
    один лишний запятой в чужом конфиге прятал бы из окна ВСЕХ.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    for encoding in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        try:
            got = json.loads(text)
        except ValueError:
            return {}
        return got if isinstance(got, dict) else {}
    return {}


def _config_readable(path: Path) -> bool:
    """Конфиг ЦЕЛ для перезаписи? True — отсутствует, пуст или разбирается в
    объект. False — файл есть и не разобрался (битый JSON): `read_config`
    вернул бы `{}`, и запись поверх стёрла бы всё (фикс F2). Лестница
    кодировок — та же, что у `read_config`: конфиг, который список умеет
    читать, перезаписи мешать не должен.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return True          # нет файла — писаться будет новый, это не порча
    if not raw.strip():
        return True          # пустой файл — пустой конфиг, не чужие настройки
    for encoding in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        try:
            got = json.loads(text)
        except ValueError:
            return False     # разобралось текстом, но не JSON — вот это порча
        return isinstance(got, dict)
    return False


def agent_name(cfg: dict, fallback: str = "Агент") -> str:
    """Имя агента: как у оболочки — `agent.name`, потом старое место, потом честное."""
    agent = cfg.get("agent")
    telegram = cfg.get("telegram")
    for got in ((agent.get("name") if isinstance(agent, dict) else None),
                (telegram.get("agent_name") if isinstance(telegram, dict) else None)):
        if isinstance(got, str) and got.strip():
            return got.strip()
    return fallback


def _resolve(base: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (base / path)


def _one(dir_: Path, agent_id: str, *, base: bool, index: int) -> Agent:
    """Собрать агента из его папки. Порт по умолчанию — по месту в списке."""
    config = dir_ / CONFIG_NAME
    cfg = read_config(config)
    port = cfg.get("port")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        port = DESK_PORT + index
    tree_raw = cfg.get("tree")
    tree = _resolve(dir_, tree_raw if isinstance(tree_raw, str) and tree_raw.strip() else "data")
    enabled = cfg.get("enabled")
    # Same interpretation as common/agents.rs: only a JSON boolean can disable.
    return Agent(
        id=agent_id,
        name=agent_name(cfg, "Агент" if base else agent_id),
        dir=dir_,
        config=config,
        tree=tree,
        port=int(port),
        enabled=enabled if isinstance(enabled, bool) else True,
        base=base,
    )


def roster(base_dir: Path) -> list[Agent]:
    """Все агенты установки: первый — корневой, дальше `agents/*` по алфавиту.

    Корневой агент есть ВСЕГДА, даже когда `helene.json` рядом с exe ещё не
    написан: до 11.09 установка без конфига открывала установщик, и список,
    который в этот момент пуст, оставил бы окно без единой строки. Пусто в
    списке и «агента нет» — разные вещи, и путать их незачем.
    """
    base_dir = desktop_layout.state(base_dir)
    out = [_one(base_dir, BASE_ID, base=True, index=0)]
    seen_ports: dict[int, str] = {out[0].port: out[0].id}
    home = base_dir / ROSTER_DIR
    kids = []
    try:
        kids = sorted((p for p in home.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
    except OSError:
        kids = []
    index = 0
    for kid in kids:
        if not (kid / CONFIG_NAME).is_file():
            continue                      # папка без конфига — не агент, а мусор
        if not ID_PATTERN.match(kid.name):
            continue                      # имя не по правилу — в адрес его не пустим
        if kid.name == BASE_ID:
            continue                      # `agents/main` спорил бы с корневым за id
        index += 1
        got = _one(kid, kid.name, base=False, index=index)
        held = seen_ports.get(got.port)
        if held:
            got.conflict = held
        else:
            seen_ports[got.port] = got.id
        out.append(got)
    return out


def find(base_dir: Path, agent_id: str) -> Agent | None:
    """Агент по id; неизвестный — None (а не корневой втихую)."""
    wanted = (agent_id or "").strip().lower()
    if not wanted:
        return None
    if wanted == BASE_ID:
        # The base is always first and wins any duplicate port in roster().
        return _one(desktop_layout.state(base_dir), BASE_ID, base=True, index=0)
    for got in roster(base_dir):
        if got.id == wanted:
            return got
    return None


def raisable(base_dir: Path) -> list[Agent]:
    """Кого поднимать: включённые и без спора за порт."""
    return [a for a in roster(base_dir) if a.enabled and not a.conflict]


def update_roster(root):
    """Migration checks the base and every eligible peer, except verified returns.

    These profiles still own data. Do not filter them out of discovery, backup,
    or the window's roster. A normal pause or missing channel is NOT a return.
    """
    active, held = [], {}
    primary = find(root, BASE_ID)
    for agent in [primary, *(a for a in raisable(root) if a.id != BASE_ID)]:
        path = agent.config
        cfg = read_config(path)
        if cfg.get('return_pending'):
            from localharness.server_return import pending_marker
            held[agent.id] = {'id': pending_marker(path, cfg, root),
                              'tree': str(agent.tree.resolve(strict=True))}
        else:
            active.append(agent)
    return active, held


def slug(name: str, taken: set[str] | None = None) -> str:
    """Имя владельца → id папки. Кириллица переводится, а не выбрасывается.

    ⚠ Без транслитерации «Мира» давала пустой slug, и второй агент назывался бы
    `agent-2` при живом имени. Имя папки владелец увидит в проводнике — оно
    обязано быть узнаваемым.
    """
    table = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    low = unicodedata.normalize("NFC", (name or "").strip().lower())
    out = "".join(table.get(ch, ch) for ch in low)
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")[:32]
    out = out or "agent"
    if not out[0].isalnum():
        out = "a" + out
    if taken:
        stem, n = out, 2
        while out in taken:
            out = f"{stem[:29]}-{n}"
            n += 1
    return out


def free_port(taken: set[int], wanted: int) -> int:
    """Первый свободный порт от желаемого вверх. Только внутри установки."""
    port = max(1024, min(int(wanted), 65000))
    while port in taken:
        port += 1
    return port


#: Ключи, которые новый агент НЕ наследует от корневого: они либо про саму
#: установку (обновление, служба, телефон), либо про то, чем агенты обязаны
#: различаться (имя, дом, порт, бот, тело). Всё остальное — мозг, ограда,
#: монтирования, ручки среды — копируется: владелец уже настроил это один раз.
_NOT_INHERITED = {
    "agent", "tree", "port", "telegram", "enabled", "setup_complete",
    "service", "update", "phone", "computer", "relay", "owner", "notifications", "return_pending",
}


def _write_config(config: Path, cfg: dict) -> None:
    """Настройки содержат ключи: права остаются частными и после архивации."""
    from localharness.private_files import write_private
    text = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
    write_private(config, text.encode('utf-8'))


@contextmanager
def _default_writer_lock(base_dir: Path):
    """Serialize installation roster creation/removal and startup-choice writes.

    Keep the lockfile named after release: unlinking it would let a new writer
    lock a different inode while an old writer still holds the first one.
    A failed/untrusted lock is a refusal, never permission to mutate unlocked.
    """
    path = desktop_layout.state(base_dir) / ".agent-default.lock"
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise RuntimeError(f"замок выбора агента — ссылка: {path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise RuntimeError(f"замок выбора агента не открыт: {exc}") from exc
    locked = False
    try:
        opened, named = os.fstat(fd), path.lstat()
        if (not stat.S_ISREG(opened.st_mode)
                or path.is_symlink() or getattr(path, "is_junction", lambda: False)()
                or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
            raise RuntimeError(f"замок выбора агента сменился при открытии: {path}")
        if os.name == "nt" and opened.st_size < 1:
            os.write(fd, b"\0")
            os.fsync(fd)
        deadline = time.monotonic() + 10.0
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise RuntimeError(f"замок выбора агента не получен: {exc}") from exc
                if time.monotonic() >= deadline:
                    raise RuntimeError("замок выбора агента занят другой операцией") from exc
                time.sleep(0.05)
        # Another writer cannot replace the name while cooperating, but a
        # foreign unlink must never turn this acquired descriptor into authority.
        named = path.lstat()
        if (path.is_symlink() or getattr(path, "is_junction", lambda: False)()
                or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
            raise RuntimeError(f"замок выбора агента сменился после захвата: {path}")
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _soul_seed_text(base_dir: Path, soul: dict | None, donor_id: str | None) -> str | None:
    """Текст сида души по параметрам create(). None — каноническая конституция.

    Сид — отдельный файл `soul-seed.md` РЯДОМ с конфигом, не ключ в нём: конфиг
    пишут машина и визард, а душу выбирает владелец, и смешивать их хранение —
    значит подарить визарду случай затереть чужое решение. Файл читает раннер
    до `ensure_layout` и НЕ удаляет: это запись о рождении.

    `inherit` с непустым `text` — это `text` (контракт UI-волны B1: текст всегда
    в поле text, донора Rust резолвит сам и зовёт CLI с --soul-from).
    `doctor` (1.4.1) — канон доктора из поставки (`resources/souls/doctor.md`):
    едет сидом, а не молчаливым каноном, чтобы рождение доктора лежало в его
    папке тем же файлом, что и рождение любого другого агента.
    """
    if not isinstance(soul, dict) or not soul:
        return None
    kind = str(soul.get("kind") or "").strip().lower()
    text = soul.get("text")
    if kind == "inherit" and isinstance(text, str) and text.strip():
        kind = "text"
    if kind == "canonical":
        return None
    if kind == "doctor":
        canon = resource_text(base_dir, ("souls", "doctor.md"))
        if canon is None:
            raise ValueError("канон доктора не найден в поставке "
                             "(resources/souls/doctor.md) — переустанови или "
                             "обнови программу")
        return canon
    if kind == "text":
        if not isinstance(text, str) or not text.strip():
            raise ValueError("soul.kind=text требует непустой soul.text — пустой текст "
                             "души не заводится")
        return text
    if kind == "inherit":
        donor = find(base_dir, donor_id or BASE_ID)
        if donor is None:
            raise ValueError(f"агент-донор не найден: {donor_id or BASE_ID} — унаследовать "
                             "душу не у кого")
        src = donor.tree / "soul" / "SOUL.md"
        try:
            got = src.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"у донора {donor.id} ещё нет души ({src}) — его дом не "
                             f"создан; запусти донора хоть раз или выбери text") from exc
        if not got.strip():
            raise ValueError(f"донор {donor.id}: душа пуста ({src}) — наследовать нечего")
        return got
    raise ValueError(f"soul.kind должен быть canonical | inherit | text | doctor, "
                     f"а не {kind!r}")


def resource_text(base_dir: Path, parts: tuple[str, ...]) -> str | None:
    """Текст ресурса поставки: resources/<parts> от корня установки. None — нет.

    `base_dir` здесь — программный корень, а не внешний реестр.
    Ищем и `resources/`, и `app/resources/`: каналы сборки кладут комплект в
    разные места, а отказ «не нашёл» по неправильному корню ломал бы кнопку
    доктора на ровном месте.
    """
    root = desktop_layout.program_for(base_dir).resolve()
    for prefix in ("resources", "app/resources"):
        cand = root.joinpath(prefix, *parts)
        try:
            return cand.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return None


def resource_files(base_dir: Path, folder: tuple[str, ...]) -> list[tuple[str, str]]:
    """Все .md-файлы папки ресурсов: [(имя, текст)]. Пусто — папки нет."""
    root = desktop_layout.program_for(base_dir).resolve()
    found: list[tuple[str, str]] = []
    for prefix in ("resources", "app/resources"):
        cand = root.joinpath(prefix, *folder)
        if not cand.is_dir():
            continue
        for path in sorted(cand.glob("*.md")):
            try:
                found.append((path.name, path.read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError):
                continue
        if found:
            break
    return found


def set_enabled(base_dir: Path, agent_id: str, enabled: bool) -> Agent:
    """Погасить/поднять ОДНОГО агента — флаг `enabled` в его конфиге, атомарно.

    До 1.4.0 флаг был (его читает `raisable`), но менять его было нечем: кнопки
    окна гасили всю установку разом. -> обновлённый агент.

    Битый JSON конфига — ОТКАЗ, а не «пустой конфиг» (фикс-волна 06.10, F2):
    `read_config` на непустом, но нечитаемом файле возвращает `{}`, и прежний
    путь `cfg["enabled"] = ... → _write_config` стирал ВСЁ — модель, бота,
    владельца — до одного ключа. Теперь: файл есть, непустой и не разобрался —
    стоп словами; починит руки владельца, а не наша запись.
    """
    base_dir = Path(base_dir)
    got = find(base_dir, agent_id)
    if got is None:
        raise ValueError(f"агент не найден: {(agent_id or '').strip() or '?'}")
    if got.base:
        raise ValueError("корневой агент — это сама установка: флаг enabled у него "
                         "не гасится, погасить установку может только владелец")
    if not _config_readable(got.config):
        raise ValueError(f"конфиг {got.config.name} агента «{got.id}» не разбирается "
                         f"как JSON — правь его руками, запись поверх стёрла бы "
                         f"настройки целиком")
    cfg = read_config(got.config)
    cfg["enabled"] = bool(enabled)
    _write_config(got.config, cfg)
    fresh = find(base_dir, got.id)
    assert fresh is not None               # только что переписали — не найтись не может
    return fresh


def set_default(base_dir: Path, agent_id: str) -> Agent:
    with _default_writer_lock(Path(base_dir)):
        return _set_default_locked(base_dir, agent_id)


def _set_default_locked(base_dir: Path, agent_id: str) -> Agent:
    """Сохранить выбранного владельцем агента для следующего старта окна.

    Это запись установки, не след переключения текущего окна. Решение и запись
    живут в одном Python-владельце ростера; оболочка лишь показывает результат.
    Читатель при старте по-прежнему терпим к повреждённому/старому файлу.
    """
    base_dir = Path(base_dir)
    wanted = (agent_id or "").strip().lower()
    got = find(base_dir, wanted)
    if got is None:
        raise ValueError(f"агента «{wanted or '?'}» в этой установке нет")
    if not got.enabled:
        raise ValueError(f"агент «{got.name}» снят в настройках — его нельзя назначать "
                         "тем, кто откроется при старте")
    if not got.base and not _config_readable(got.config):
        raise ValueError(f"конфиг агента «{got.id}» не разбирается как JSON — "
                         "сохранённый выбор не менялся")

    base_dir = desktop_layout.state(base_dir)
    path = base_dir / "agent-default.json"
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError(f"выбор агента — ссылка: {path}; сохранённый выбор не менялся")
    data = json.dumps({"id": got.id}, ensure_ascii=False, indent=2)
    fd, name = tempfile.mkstemp(prefix=".agent-default-", suffix=".tmp", dir=base_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return got


class RemovalPartialError(RuntimeError):
    """The agent is in the attic; preference cleanup did not finish."""


def remove_agent(base_dir: Path, agent_id: str, attic: Path | None = None) -> Path:
    with _default_writer_lock(Path(base_dir)):
        return _remove_agent_locked(base_dir, agent_id, attic)


def _remove_agent_locked(base_dir: Path, agent_id: str, attic: Path | None) -> Path:
    """Убрать агента: папку `agents/<id>` ЦЕЛИКОМ — в чердак. -> куда легла.

    Не стирается, а переносится (слово владельца 06.10: «возможность полностью
    удалить папку агента» — с сохранением нажитого): конфиг, сид души и старый
    внутренний дом уезжают в `<чердак>/<id>-<UTC-штамп>/`. Внешний дом остаётся
    на месте, его адрес сохранён в архивном конфиге. Повторное удаление того же
    id даёт новую папку — ничего не затирается. Отказ: корневой агент (он и есть
    установка), отсутствующий id, недоступный чердак — тогда агент остаётся на
    месте, а не исчезает молча.
    """
    program = desktop_layout.program_for(base_dir)
    base_dir = desktop_layout.state(program)
    wanted = (agent_id or "").strip().lower()
    if not wanted:
        raise ValueError("не назван агент: пустой id")
    if wanted == BASE_ID:
        raise ValueError("корневой агент — это сама установка; удалить его нельзя")
    if not ID_PATTERN.match(wanted):
        raise ValueError(f"имя агента не по правилу: {wanted!r}")
    dir_ = base_dir / ROSTER_DIR / wanted
    if dir_.is_symlink() or getattr(dir_, "is_junction", lambda: False)():
        raise ValueError(f"папка агента — ссылка: {dir_}; агент не тронут")
    if not dir_.is_dir():
        raise ValueError(f"агента нет: папки {dir_} не существует")
    if not attic:
        # A normal desktop removal keeps the settings with the user's profiles,
        # not in a programme wrapper that a clean update may later retire. A
        # portable drive still needs a same-volume archive for atomic rename.
        attic = (base_dir / 'removed' if base_dir != program
                 else base_dir.parent / '_state' / 'attic')
        raw = read_config(dir_ / CONFIG_NAME).get('tree')
        if isinstance(raw, str) and Path(raw).is_absolute():
            peers = portable_profile.peer_root(program=program).resolve()
            if (Path(raw).parent.parent == peers and peers.is_dir()
                    and peers.stat().st_dev == dir_.stat().st_dev):
                attic = peers / 'removed'
    attic = Path(attic)
    if attic.is_symlink() or getattr(attic, "is_junction", lambda: False)():
        raise ValueError(f"чердак — ссылка: {attic}; агент не тронут")
    preference = base_dir / "agent-default.json"
    if preference.is_symlink() or getattr(preference, "is_junction", lambda: False)():
        raise ValueError(f"выбор агента — ссылка: {preference}; агент не тронут")
    if preference.exists() and not preference.is_file():
        raise ValueError(f"выбор агента не файл: {preference}; агент не тронут")
    try:
        raw_preference = preference.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw_preference = ""
    except UnicodeError:
        raw_preference = ""  # malformed choice stays byte-identical
    except OSError as exc:
        raise RuntimeError(f"выбор агента не читается ({preference}): {exc}; агент не тронут") from exc
    try:
        saved = json.loads(raw_preference)
    except ValueError:
        saved = None
    selected = saved.get("id") if isinstance(saved, dict) else None
    clear_default = isinstance(selected, str) and selected.strip().lower() == wanted
    try:
        attic.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"чердак недоступен ({attic}): {exc} — агент не тронут") from exc
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest = attic / f"{wanted}-{stamp}"
    n = 1
    while dest.exists():
        dest = attic / f"{wanted}-{stamp}-{n}"
        n += 1
    try:
        # ⚠ Живой случай 06.10 (четыре половинки в attic установки): у агента,
        # чьи процессы ещё живы (служебная установка отпускает их только своим
        # перезапуском), shutil.move ловит отказ rename и молча деградирует в
        # copytree+rmtree — половина файлов уезжает в чердак, rmtree спотыкается
        # об открытый процессом файл, и в attic остаётся ПОЛОВИНА агента, которую
        # владелец принимает за целую. rename на одном диске атомарен: либо папка
        # уехала целиком, либо не тронута вовсе — третьего нет. Чужой диск (EXDEV) —
        # экзотика, и там честнее отказать с словом, чем тихо кромсать.
        os.rename(dir_, dest)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 5 or isinstance(exc, PermissionError):
            raise RuntimeError(
                f"Система не дала перенести папку агента — его движок ещё "
                f"работает. Погаси агента (и перезапусти службу, если она его "
                f"держит), затем удаляй снова. Агент не тронут. ({exc})"
            ) from exc
        if getattr(exc, "errno", None) == errno.EXDEV:
            raise RuntimeError(
                f"чердак на другом диске, чем установка ({dir_} → {dest}): "
                f"перенос агента с живыми процессами небезопасен — погаси "
                f"агента и повтори") from exc
        raise RuntimeError(f"перенос в чердак не удался ({dir_} → {dest}): {exc} — "
                           f"агент остался на месте") from exc
    if clear_default:
        try:
            if preference.is_symlink() or getattr(preference, "is_junction", lambda: False)():
                raise OSError(f"выбор агента стал ссылкой: {preference}")
            preference.unlink()
        except OSError as exc:
            raise RemovalPartialError(
                f"агент уже перенесён в чердак {dest}, но выбор при старте остался "
                f"в {preference} ({exc}); выбери другого агента или исправь файл"
            ) from exc
    return dest


def create(base_dir: Path, name: str, *, brain_from_base: bool = True,
           soul: dict | None = None, donor_id: str | None = None) -> Agent:
    """Завести нового агента: папка, конфиг, свободный порт. Ничего не поднимает.

    Резервируем пустой дом вне установки. Засевает его только раннер при первом
    старте (`boot.ensure_layout`), по одноразовой квитанции у конфига.
    `soul` — {kind: canonical|inherit|text, text?}: каким текстом родится душа
    (см. `_soul_seed_text`); сид ложится файлом `soul-seed.md` рядом с конфигом,
    конфиг души не знает. Проверка сида — ДО записи агента (после открытия
    постоянного замка установки): отказ не оставляет половину агента.
    """
    with _default_writer_lock(Path(base_dir)):
        return _create_locked(base_dir, name, brain_from_base=brain_from_base,
                              soul=soul, donor_id=donor_id)


def _create_locked(base_dir: Path, name: str, *, brain_from_base: bool,
                   soul: dict | None, donor_id: str | None) -> Agent:
    program = desktop_layout.program_for(base_dir)
    base_dir = desktop_layout.state(program)
    others = roster(base_dir)
    # Include the always-present main agent. The same held lock covers the
    # count, slug/port choice and completed birth, so two CLI callers cannot
    # both claim the last slot or race a cooperating remove.
    if len(others) >= 16:
        raise ValueError("шестнадцать агентов в одной установке — это уже сервер, а не рабочий стол")
    seed_text = _soul_seed_text(program, soul, donor_id)
    agent_id = slug(name, {a.id for a in others} | {BASE_ID})
    dir_ = base_dir / ROSTER_DIR / agent_id
    dir_.parent.mkdir(parents=True, exist_ok=True)
    if dir_.exists():
        raise ValueError(f"папка агента уже существует вне реестра: {dir_}; "
                         "не перезаписываю её при рождении")
    tree = portable_profile.new_peer_tree(program, agent_id, (a.tree for a in others))
    root = read_config(base_dir / CONFIG_NAME) if brain_from_base else {}
    cfg: dict = {k: v for k, v in root.items() if k not in _NOT_INHERITED}
    if program != base_dir:
        cfg = portable_profile.rebase_program(cfg, program)
    else:
        # Старые установки: от папки агента два уровня вверх (`agents/<id>/`).
        for key, default in (("python", DEFAULT_PYTHON), ("app", "app/deskapp.py"),
                             ("runner", "app/localharness/runner.py"), ("code", "tree")):
            raw = str(root.get(key) or default)
            cfg[key] = raw if Path(raw).is_absolute() else f"../../{raw}"
    cfg["mode"] = str(root.get("mode") or "local")
    named = (name or "").strip() or agent_id
    cfg["agent"] = {"name": named}
    # Владелец тот же, а вот КОМНАТА окна зовётся именем своего агента: она и
    # есть «разговор с ним». Унаследованная от корневого, она подписывала бы
    # переписку с новым агентом чужим именем — поймано живой пробой окна 11.09.
    cfg["owner"] = {**dict(root.get("owner") or {}), "room": named}
    cfg["tree"] = str(tree)
    cfg["backup"] = dict(root.get("backup") or {}, dir=str(tree.parent / "backups"))
    voice = root.get('voice')
    if isinstance(voice, dict) and voice.get('tts_reference'):
        from localharness.component_store import reference_path
        donor = next(agent for agent in others if agent.base)
        reference = reference_path(donor.tree, voice['tts_reference'], program=program)
        cfg['voice'] = dict(voice, tts_reference=str(reference.resolve()))
    # A new agent has neither the donor's account binding nor its permission
    # to send audio. Keep both Codex lanes off until separately opted in.
    if isinstance(voice, dict):
        fresh = cfg['voice'] = dict(cfg['voice'])
        fresh.pop('codex_enabled', None)
        fresh.pop('codex_voice', None)
        if fresh.get('voice') == 'codex':
            fresh['speak'] = False
        if fresh.get('recognition') == 'codex':
            fresh['enabled'] = False
    cfg["port"] = free_port({a.port for a in others}, DESK_PORT + len(others))
    cfg["telegram"] = {"bot_token": "", "owner_id": int((root.get("telegram") or {}).get("owner_id") or 0)}
    # Тело — своя дверь у каждого: один порт моста на двоих означал бы, что
    # рукой `computer` второго агента водит тело первого.
    body_ports = set()
    for other in others:
        got = read_config(other.config).get("computer") or {}
        if isinstance(got, dict) and isinstance(got.get("port"), int):
            body_ports.add(int(got["port"]))
    cfg["computer"] = {"enabled": False,
                       "port": free_port(body_ports, BODY_PORT + len(others)),
                       "scopes": list((root.get("computer") or {}).get("scopes")
                                      or COMPUTER_SCOPES)}
    # Своего реле второй агент не поднимает: подписка одна, порт один, и
    # поднятое дважды реле дерётся за него само с собой.
    # Auxiliary images reuse the subscription port/key when inherited.
    cfg["relay"] = {**(root.get("relay") or {}), "enabled": False}
    # Publish config and seeds as one roster entry. A failed reservation never
    # adopts a pre-existing directory, even if the same name was used before.
    with tempfile.TemporaryDirectory(dir=base_dir, prefix='.agent-') as tmp:
        staged = Path(tmp)
        _prepare_birth(program, staged, cfg, soul, seed_text)
        with ExitStack() as reservation:
            tree.parent.mkdir(mode=0o700, parents=True)
            reservation.callback(tree.parent.rmdir)
            tree.mkdir(mode=0o700)
            reservation.callback(tree.rmdir)
            portable_profile.forget_peer(base_dir, dir_ / CONFIG_NAME)
            staged.rename(dir_)
            reservation.pop_all()
    got = find(base_dir, agent_id)
    assert got is not None                # только что записали — не найтись не может
    return got


def _prepare_birth(base_dir, dir_, cfg, soul, seed_text):
    # Positive provenance stays outside the home even after data loss.
    with (dir_ / 'kit-birth.json').open('x', encoding='utf-8') as sink:
        json.dump({'schema': 1, 'state': 'prepared', 'source': 'agents.create',
                   'tree': cfg['tree']}, sink)
        sink.flush()
        os.fsync(sink.fileno())
    _write_config(dir_ / CONFIG_NAME, cfg)
    if seed_text is not None:
        # Запись о рождении: раннер прочтёт её до ensure_layout и НЕ удалит.
        (dir_ / SEED_NAME).write_text(seed_text, encoding="utf-8", newline="\n")
    # Знания рождения (1.4.1, доктор): kind=doctor кладёт рядом с сидом души
    # папку skills-seed/ — раннер по первому старту отнесёт их в soul/skills/.
    # Тот же принцип, что у сида: файл рождения, а не ключ конфига; ничего не
    # удаляем. Отсутствие знаний — не ошибка: канон без знаний честнее кнопки,
    # которая молча не работает.
    kind = str((soul or {}).get("kind") or "").strip().lower()
    if kind == "doctor":
        for fname, text in resource_files(base_dir, ("doctor-skills",)):
            seed_dir = dir_ / "skills-seed"
            seed_dir.mkdir(exist_ok=True)
            (seed_dir / fname).write_text(text, encoding="utf-8", newline="\n")
