# -*- coding: utf-8 -*-
"""Перенос агента: один архив — и он живёт в другом месте.

Что такое «агент» для переноса: папка данных `data/` целиком (память,
конституция, навыки, рабочая папка, личный git `data/.git`, вход в ChatGPT
`data/relay/local_auth`, сессия Telegram `data/telegram`) плюс настройки
`helene.json` (имена, модель с ключом, Telegram, реле) и паспорт
`helene-carry.json` (кто, откуда, когда, какой версии, что внутри — и где
лежат секреты). Код (`tree/`, `app/`) и рантайм целиком в архив НЕ входят: это
поставка, она есть в каждой установке своя. Но ПРАВКИ агента в своём коде — его, и
с 1.2.5 они едут (`code/` в архиве): «Йоно может вернуться… или её дом переедет с
ней?» (владелец, 28.09). Правкой считается отличие от чистой версии, с которой агент
начинал (`pristine/<версия>.zip` у установки на ПК, чистый исходник исполнителя на
сервере, отпечатки выпуска); на новом месте они ложатся на его код тем же
переносчиком, что при обновлении (`server/updater/codecarry.py`), а что не легло —
агенту в `data/workspace/carry-<версия>/`. Сравнить не с чем — едет весь прежний код,
и агент получает его папкой.

Экспорт — `python carry.py export --config helene.json [--out путь.zip]`,
та же команда стоит за кнопкой «Экспорт агента» в Настройках и за
`helene-setup.exe --export`. Импорт — `python carry.py import --config
helene.json --archive путь.zip`: прежняя `data/` (если была) отходит в
`data.before-<штамп>/` и не удаляется, конфиг сливается по правилу ниже.
Если на POSIX данные занимали весь ~/Helene, новый профиль получает свою
подпапку внутри desktop/imports: настройки и соседи не перемещаются.
Обратный перенос сервер → ПК — тем же архивом.

Формат v1 — для обычных файлов. После перехода на SQL (даже при возврате
к файлам) нужен v2: сначала останови агента. Везём целый профиль, а не
смесь двух баз; до замены проверяем копию и совместимость местного ядра.

⚠ Секреты в архиве. Ключ модели, токен бота, вход ChatGPT и сессия Telegram
едут внутри — иначе агент на новом месте нем. Паспорт перечисляет их
поимённо, а экспорт печатает об этом прямо. Архив — не для пересылки
посторонним.

Что из `data/` НЕ едет: `body/` (тело руки computer живёт на машине, не с
агентом), журналы (`*.log`), замок дерева и ключ окна (`memory/.state/
harness.lock`, `desk-token`, `body.json` — они принадлежат хосту), стыки
`workspace/mnt/` (это чужие папки владельца, а не его), `models/` (модели
голоса: 0,5–1,6 ГБ снаряжения машины, качаются заново одной кнопкой),
`__pycache__`.

Правило слияния конфига при импорте: у АРХИВА берутся блоки про агента —
`agent`, `owner`, `model`, `telegram`, `relay`, `env`, `update`; у МЕСТА
остаются блоки про хост — `mode`, `python`, `app`, `runner`, `tree`, `code`,
`port`, `agent_mode`, `sandbox`, `service`, `computer`, `phone`, `installed`.
На сервере (см. `server/`) это значит: агент приезжает со своей моделью и
именем, а ограда, порт и раскладка папок — местные.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
import datetime as dt
import hashlib
import json
import os
import platform
import shutil
import socket
import sqlite3
import stat as _stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

if __name__ == '__main__':  # embedded Python need not put the script or app on sys.path
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here), str(here.parent)]

from localharness.data_relocation import EPHEMERAL

SCHEMA = "helene.carry.v1"
LIFE_SCHEMA = "helene.carry.v2"
LIFE_READERS = ('tree/forks_runtime.py', 'tree/forks_service.py', 'app/localharness/life_storage.py',
                'app/localharness/carry.py', 'app/localharness/runner.py')
PASSPORT = "helene-carry.json"
CONFIG_NAME = "helene.json"

#: Блоки конфига, которые едут с агентом (архив побеждает при импорте).
AGENT_KEYS = ("agent", "owner", "model", "telegram", "relay", "env", "update", "voice")
#: Блоки конфига, которые остаются за местом (архив их не трогает).
HOST_KEYS = ("return_pending", "mode", "python", "app", "runner", "tree", "code", "port", "agent_mode",
             "sandbox", "service", "computer", "phone", "installed", "setup_complete",
             "read_dotenv", "base", "key", "backup")

#: Что в `data/` не едет: относительные пути (с завершающим `/` — папка целиком)
#: и маски имён.
SKIP_PATHS = ("body/", "workspace/.fence/", "workspace/.tmp/",
              # 1.2.5, сервер: ключ окна надзора и папка канала (устройства, журнал записок) —
              # принадлежат этому хосту и каналу, не агенту.
              ".serverboot/", ".channel/", "owner-stop.json",
              "relay/logs/", "memory/.state/harness.lock", "memory/.state/desk-token",
              "memory/.secrets/helene-codex-voice-ipc/",  # Host IPC (including private token staging).
              "memory/.state/forks.service.lock", "memory/.state/forks2.lease",
              "memory/.state/body.json",
              "memory/.state/phone-access/", # tunnel binary, origin and menu lease belong to this host
              "memory/.state/server-transfer.json", "memory/.state/server-transfer.lock",
              "memory/.state/server-transfer-history/",
              "memory/.state/server-transfer-archives/",
              # Модели голоса (`models/whisper`, 0,5–1,6 ГБ) — не агент, а
              # снаряжение машины: они скачиваются заново одной кнопкой, а в
              # архиве превратили бы перенос памяти в перенос гигабайтов.
              "models/", ".helene-component-pins.json", *sorted(EPHEMERAL))
SKIP_NAMES = ("__pycache__", ".pytest_cache")
#: 12.11: journals are the agent's own work and travel too («память, код, проекты — всё»).
SKIP_SUFFIXES = (".pyc",)
HOST_LOGS = (".log", ".log.1")
#: Links and junctions inside data/, recreated on import; what stays behind and why.
LINKS = "helene-links.json"
#: Chosen external projects travel inside the agent's own folder.
PROJECTS_DIR = "workspace/projects"
MOUNTS_DIR = "workspace/mnt"

#: Где в архиве лежат секреты — паспорт называет их поимённо.
SECRET_SPOTS = (
    (f"{CONFIG_NAME}: model.key", lambda cfg, data: bool(((cfg.get("model") or {}).get("key") or "").strip())),
    (f"{CONFIG_NAME}: telegram.bot_token", lambda cfg, data: bool(((cfg.get("telegram") or {}).get("bot_token") or "").strip())),
    ("data/relay/local_auth (вход ChatGPT)", lambda cfg, data: (data / "relay" / "local_auth").is_dir()),
    ("data/telegram (сессия аккаунта)", lambda cfg, data: (data / "telegram").is_dir()),
    ("data/memory/llm.json (выбор мозга с ключом)", lambda cfg, data: (data / "memory" / "llm.json").is_file()),
    ("data/memory/.secrets/fish/api-key (Fish)", lambda cfg, data: (data / "memory/.secrets/fish/api-key").is_file()),
)


def _read_config(path: Path) -> dict:
    raw = path.read_bytes()
    if raw[:3] == b"\xef\xbb\xbf":
        text = raw[3:].decode("utf-8")
    elif raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8")
    cfg = json.loads(text)
    if not isinstance(cfg, dict):
        raise ValueError(f"{path}: верхний уровень должен быть объектом")
    return cfg


def _write_config(path: Path, cfg: dict) -> None:
    from private_files import write_private
    write_private(path,(json.dumps(cfg,ensure_ascii=False,indent=2)+'\n').encode())


def tree_of(config_path: Path, cfg: dict) -> Path:
    from localharness import carry_scope
    if carry_scope.desktop_program(config_path):
        return carry_scope.configured_roots(config_path, cfg)['data']
    raw = str(cfg.get("tree") or "data")
    tree = Path(raw)
    return tree if tree.is_absolute() else (config_path.parent / tree).resolve()


def _is_reparse(path: Path) -> bool:
    """Стык (junction) или символическая ссылка: внутрь не ходим."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if _stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x400)      # FILE_ATTRIBUTE_REPARSE_POINT


def _skip(rel: str, name: str) -> bool:
    posix = rel.replace("\\", "/")
    if posix.casefold() == 'owner-stop.json':
        return True
    if posix.startswith('.python-desktop-status.') and posix.endswith('.tmp'):
        return True
    for p in SKIP_PATHS:
        if p.endswith("/"):
            if posix == p.rstrip("/") or posix.startswith(p):
                return True
        elif posix == p:
            return True
    if name in SKIP_NAMES:
        return True
    # Process journals in the data root (runner.log, deskapp.log …) diagnose this
    # computer; journals inside the agent's work and projects travel with it.
    if "/" not in posix and name.endswith(HOST_LOGS):
        return True
    return any(name.endswith(s) for s in SKIP_SUFFIXES)


def _project_slug(path: Path, taken: set) -> str:
    base = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in path.name).strip("-.") or "project"
    name, n = base, 2
    while name.casefold() in taken:
        name, n = f"{base}-{n}", n + 1
    taken.add(name.casefold())
    return name


def _scan(data: Path, projects=(), *, desktop_home=None) -> dict:
    """Everything of data/ for the archive, plus chosen external projects. Nothing silently.

    -> files [(source, arcname)], empty directories (arcnames), links recreated on
    import, projects {original: folder}, and `left` — what stays here, with reasons.
    Host-owned paths (SKIP_PATHS) remain the named exclusions of the passport.
    """
    data = Path(data)
    home = data.resolve()
    from localharness.carry_scope import home_exclusions, excluded_at, reserved_project, desktop_backup
    excluded = home_exclusions(home)

    def skip(rel, name):
        return excluded_at(rel, excluded) or _skip(rel, name)

    chosen = {}
    taken = {p.name.casefold() for p in (data / PROJECTS_DIR).iterdir()} if (data / PROJECTS_DIR).is_dir() else set()
    for raw in projects:
        try:
            path = Path(raw).resolve(strict=True)
        except (OSError, RuntimeError):
            raise ValueError(f"Выбранной папки проекта больше нет: {raw}. Открой перенос заново.") from None
        if (not path.is_dir() or path.is_relative_to(home) or home.is_relative_to(path)
                or reserved_project(path, desktop_home, home)):
            raise ValueError(f"Проект для переноса должен быть отдельной папкой вне данных агента: {raw}")
        chosen[path] = _project_slug(path, taken)
    result = {"files": [], "empty": [], "links": [], "left": [], "projects": {}}
    backups = set()

    def walk(top: Path, prefix: str, host_rules: bool):
        def unreadable(error):
            raise ValueError('Не удалось прочитать папку переноса: ' + str(error.filename)) from error
        for root, dirs, files in os.walk(top, onerror=unreadable):
            root_p = Path(root)
            rel_root = root_p.relative_to(top).as_posix()
            rel_root = "" if rel_root == "." else rel_root
            at = lambda name: f"{rel_root}/{name}" if rel_root else name  # noqa: E731
            keep, kept = [], 0
            for d in dirs:
                rel = at(d)
                if host_rules and skip(rel + "/", d):
                    continue
                if _is_reparse(root_p / d):
                    result["links"].append((prefix + rel, root_p / d))
                    continue
                if host_rules and rel_root == MOUNTS_DIR:
                    # A mounted folder that is not a link (a bind mount): the owner's, not the agent's.
                    result["left"].append({"path": rel, "target": "", "reason": "подключённая папка остаётся на этом компьютере"})
                    continue
                keep.append(d)
            dirs[:] = keep
            for f in files:
                rel = at(f)
                if host_rules and skip(rel, f):
                    continue
                if _is_reparse(root_p / f):
                    result["links"].append((prefix + rel, root_p / f))
                    continue
                if not _stat.S_ISREG((root_p / f).lstat().st_mode):
                    raise ValueError('Специальный файл требует отдельного переноса: ' + str(root_p / f))
                if desktop_home and desktop_backup(root_p / f):
                    backups.add(root_p / f)
                    result.setdefault('host_backups', []).append(prefix + rel)
                    continue
                result["files"].append((root_p / f, "data/" + prefix + rel))
                kept += 1
            if rel_root and not keep and not kept:
                result["empty"].append("data/" + prefix + rel_root + "/")
    walk(data, "", True)
    for path, slug in chosen.items():
        prefix = f"{PROJECTS_DIR}/{slug}/"
        result["projects"][str(path)] = prefix.rstrip("/")
        walk(path, prefix, False)
    links, left = [], list(result["left"])
    for rel, path in result["links"]:
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            left.append({"path": rel, "target": "", "reason": "ссылка никуда не ведёт"})
            continue
        place = None
        if target in backups:
            result['host_backups'].append(rel)
            continue
        if target.is_relative_to(home):
            inner = target.relative_to(home).as_posix()
            if inner == "." or skip(inner + ("/" if target.is_dir() else ""), target.name):
                left.append({"path": rel, "target": str(target), "reason": "ведёт в служебную папку этого компьютера"})
                continue
            place = inner
        else:
            for project, slug in chosen.items():
                if target == project or target.is_relative_to(project):
                    tail = target.relative_to(project).as_posix()
                    place = f"{PROJECTS_DIR}/{slug}" + ("" if tail == "." else "/" + tail)
                    break
        if place is None:
            left.append({"path": rel, "target": str(target),
                         "reason": "проект остался на этом компьютере" if target.is_dir() else "файл вне папки агента"})
            continue
        if rel == place or rel.startswith(place + "/"):
            left.append({"path": rel, "target": str(target), "reason": "ссылка указывает сама на себя"})
            continue
        links.append({"path": rel, "target": place, "directory": target.is_dir()})
    result["links"], result["left"] = links, left
    return result


def _make_link(path: Path, target: Path, directory: bool) -> None:
    """Directory: junction on Windows, relative symlink elsewhere. Never follow an existing path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if directory:
        target.mkdir(parents=True, exist_ok=True)
    if os.name == "nt" and directory:
        import _winapi
        _winapi.CreateJunction(str(target), str(path))
    else:
        path.symlink_to(os.path.relpath(target, path.parent), target_is_directory=directory)


def _git_head(data: Path) -> str:
    git = shutil.which("git")
    if not git or not (data / ".git").exists():
        return ""
    try:
        out = subprocess.run([git, "-C", str(data), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%dT%H%M%S")


# --- правки агента в своём коде (1.2.5) ---------------------------------------------------

CODE_PREFIX = "code/"
CODE_MANIFEST = "code/manifest.json"


def _codecarry():
    """Переносчик правок кода — рядом с исполнителем обновлений (он же у установщика ПК)."""
    here = Path(__file__).resolve()
    for cand in (here.parents[1] / "server" / "updater", here.parents[2] / "server" / "updater"):
        if (cand / "codecarry.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            import codecarry  # noqa: PLC0415
            return codecarry
    return None


def _install_version(root: Path, cfg: dict) -> str:
    version = str((cfg.get("installed") or {}).get("version") or "")
    if version:
        return version
    try:
        return str(json.loads((root / "helene-build.json").read_text("utf-8-sig")).get("version") or "")
    except (OSError, ValueError):
        return ""


def _code_base(cc, root: Path, version: str, work: Path):
    """Чистая версия, с которой агент начинал: (папка, отпечатки, откуда) — что нашлось."""
    base = cc.open_pristine(cc.pristine_path(root, version), work) if version else None
    if base is not None:
        return base, None, "pristine"
    server = root / ".updater" / "pristine" / version
    if version and all((server / n).is_dir() for n in cc.CODE_DIRS):
        return server, None, "pristine"
    prints = cc.shipped_prints(version, cc.flavor_of(root)) if version else None
    return None, prints, ("prints" if prints else "")


def _export_code(zf: zipfile.ZipFile, config_path: Path, cfg: dict, program: Path) -> dict:
    """Правки агента в `tree/` и `app/` — в архив. -> строка для паспорта."""
    cc = _codecarry()
    if cc is None:
        return {"note": "переносчика правок кода нет в этой установке — код не поехал"}
    from localharness.carry_scope import program_roots
    roots = program_roots(config_path, cfg, program)
    directories = {"tree": roots["code"], "app": roots["application"]}
    if not (directories["tree"] / "agent.py").is_file():
        return {"note": "кода агента рядом с настройками нет — везти нечего"}
    version = _install_version(program, cfg)
    work = Path(tempfile.mkdtemp(prefix="helene-carry-code-"))
    try:
        base_root, prints, base_kind = _code_base(cc, program, version, work)
        manifest = {"version": version, "flavor": cc.flavor_of(program), "base": base_kind,
                    "edited": [], "prints": {}, "whole": False}
        if not base_kind:
            # Сравнить не с чем — весь прежний код: пусть агент разберёт сам (как на сервере).
            manifest["whole"] = True
            for name in cc.CODE_DIRS:
                for rel, kind in cc.snapshot(directories[name], tuple(cc.DESK_SKIP[name])).items():
                    blob = cc.read_plain(directories[name] / rel) if kind[0] == "file" else None
                    if blob is not None:
                        zf.writestr(f"{CODE_PREFIX}whole/{name}/{rel}", blob)
            zf.writestr(CODE_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
            return {"base": "", "whole": True, "version": version}
        for name in cc.CODE_DIRS:
            skip = tuple(cc.DESK_SKIP[name])
            snap = cc.hashes_snapshot(prints, name) if base_root is None else None
            base_dir = base_root / name if base_root is not None else None
            for rel in cc.code_edits(base_dir, directories[name], skip=skip, base_snap=snap):
                path = f"{name}/{rel}"
                manifest["edited"].append(path)
                mine = cc.read_plain(directories[name] / rel)
                if mine is not None:
                    zf.writestr(f"{CODE_PREFIX}mine/{path}", mine)
                if base_dir is not None:
                    blob = cc.read_plain(base_dir / rel)
                    if blob is not None:
                        zf.writestr(f"{CODE_PREFIX}base/{path}", blob)
                elif (prints or {}).get(path):
                    manifest["prints"][path] = prints[path]
        zf.writestr(CODE_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
        return {"base": base_kind, "edited": len(manifest["edited"]), "version": version}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _import_code(zf: zipfile.ZipFile, root: Path, data: Path, *, life=False) -> dict:
    """Правки агента из архива — на код этой установки. -> отчёт для расписки."""
    names = set(zf.namelist())
    if CODE_MANIFEST not in names:
        return {}
    cc = _codecarry()
    if cc is None:
        return {"note": "переносчика правок кода нет в этой установке — правки остались в архиве (code/)"}
    manifest = json.loads(zf.read(CODE_MANIFEST).decode("utf-8"))
    version = str(manifest.get("version") or "")
    here = _install_version(root, _read_config(root / CONFIG_NAME) if (root / CONFIG_NAME).is_file() else {})
    work = Path(tempfile.mkdtemp(prefix="helene-carry-code-"))
    try:
        for name in names:
            if name.startswith(CODE_PREFIX) and not name.endswith("/") and _safe_member(name) \
                    and name != CODE_MANIFEST:
                target = work / name[len(CODE_PREFIX):]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(name))
        if manifest.get("whole"):
            folder = cc.materials_folder(data, version or "?", tag="carry")
            shutil.copytree(work / "whole", folder / "old-code")
            (folder / "README.md").write_text(
                f"# Переезд: твой прежний код ({version or 'версия неизвестна'})\n\n"
                "Сравнить его с чистой версией там, откуда ты переехал, было не с чем — поэтому "
                "здесь, в `old-code/`, он целиком. Сравни с нынешним `tree/` и `app/` сам и "
                "перенеси своё.\n", "utf-8")
            return {"whole": True, "folder": f"workspace/{folder.name}",
                    "summary": "сравнить код было не с чем — прежний код агенту папкой"}
        # Do not let an automatic code merge replace the reader just admitted
        # for this data. Keep both sides of such a patch together for review.
        if life and (any(str(p).casefold() in LIFE_READERS for p in manifest.get('edited', ())) or
                     any((work / side / path).exists() for side in ('mine', 'base') for path in LIFE_READERS)):
            folder = cc.materials_folder(data, version or "?", tag="carry")
            shutil.copytree(work, folder / 'code')
            return {'folder': f'workspace/{folder.name}',
                    'summary': 'Правки затрагивают чтение памяти. Сохранены отдельно, местное ядро не изменено.'}
        report = {"edited": [], "carried": [], "merged": [], "conflicts": [], "skipped": []}
        materials, diffs = [], []
        labels = (f"агент ({version})", f"чистая {version}", f"здесь {here or '?'}")
        budget = [cc.MAX_MATERIALS]
        prints = manifest.get("prints") or {}
        edited = [str(p) for p in manifest.get("edited") or []]
        for name in cc.CODE_DIRS:
            base_dir = work / "base" / name
            # Снимок базы — только правленые пути: по содержимому, где оно приехало, иначе по отпечатку.
            snap = {}
            head = name + "/"
            for path in edited:
                if not path.startswith(head):
                    continue
                rel = path[len(head):]
                blob = cc.read_plain(base_dir / rel)
                if blob is not None:
                    snap[rel] = ("file", hashlib.sha256(blob).hexdigest(), None)
                elif prints.get(path):
                    snap[rel] = ("file", str(prints[path]), None)
            rep = cc.carry_code(base_dir if base_dir.is_dir() else None, work / "mine" / name, root / name,
                                work=work / ".merge", labels=labels, prefix=name, budget=budget,
                                base_snap=snap, skip=tuple(cc.DESK_SKIP[name]))
            for key in report:
                report[key].extend(rep[key])
            materials.extend(rep["materials"])
            diffs.extend(rep["diff"])
        if report["edited"]:
            folder = cc.materials_folder(data, version or "?", tag="carry")
            readme = cc.materials_readme(report, version, here or "эту установку").replace(
                "# Обновление", "# Переезд", 1)
            cc._put(folder, ["README.md"], readme.encode("utf-8"))
            cc._put(folder, ["edits.diff"], "".join(diffs).encode("utf-8")[:cc.MAX_DIFF])
            for row in materials:
                parts = row["path"].split("/")
                for side in ("mine", "base", "theirs", "merged"):
                    blob = row.get(side)
                    if blob is not None:
                        cc._put(folder, parts[:-1] + [f"{parts[-1]}.{side}"], blob)
            report["folder"] = f"workspace/{folder.name}"
        report["summary"] = (f"правок агента в коде: {len(report['edited'])}; легло "
                             f"{len(report['carried']) + len(report['merged'])}, не легло "
                             f"{len(report['conflicts'])}")
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _portable_git(scan, config_path, cfg, temporary, program):
    """Replace forward worktree pointers with independent, verified Git histories."""
    from localharness.carry_git import standalone
    from localharness.carry_scope import configured_roots
    cc = _codecarry()
    git = cc._bundled_git(program) if cc is not None else None
    def members(path, prefix):
        return [(item, prefix + '/' + item.relative_to(path).as_posix())
                for item in sorted(path.rglob('*')) if item.is_file()]
    files = []
    for source, arc in scan['files']:
        if source.name == '.git':
            portable = standalone(source.parent, temporary / str(len(files)) / '.git', git=git)
            files.extend(members(portable, arc))
        else:
            files.append((source, arc))
    scan['files'] = files
    code = configured_roots(config_path, cfg, program=program)['code']
    pointer = code / '.git'
    if not pointer.exists() and not pointer.is_symlink():
        return None
    return standalone(code, temporary / 'code' / '.git', git=git)


def _check_life_members(zf: zipfile.ZipFile, links: dict, life: bool) -> None:
    """Older exporters have no Life flag. Check the actual portable names."""
    from localharness.life_storage import ENROLLMENT_MARKERS
    state = 'memory/.state/'
    markers = {state + leaf for leaf in ENROLLMENT_MARKERS}
    sidecars = {state + 'forks2.sqlite3' + s for s in ('-wal','-shm','-journal')}
    for info in zf.infolist():
        if not info.filename.startswith('data/'):
            continue
        name = info.filename[len('data/'):].casefold().rstrip('/')
        if not life and name in markers and (name != state + 'forks.service' or info.file_size or info.is_dir()):
            raise RuntimeError('carry_v1_enrolled_life')
        if life and name in sidecars:
            raise RuntimeError('carry_unsealed_life_database')
    # Links are created separately, after extraction. A redirected marker or
    # its parent would make the member list insufficient to establish absence.
    for row in links.get('links') or []:
        path = Path(str(row.get('path') or '').replace('\\', '/')).as_posix().casefold()
        if path in ('owner-stop.json', 'memory', 'memory/.state') or path.startswith((state+'forks', state+'epoch')):
            raise RuntimeError('carry_linked_life_state')


@contextmanager
def _cold(tree, *, transfer=False):
    """Use the runner's birth lease. A VPS transfer already owns it."""
    if transfer:
        import boot  # server_transfer imports boot by its top-level name
        path = boot.tree_lock_path(tree)
        owner = boot._read_lock(path)
        if (boot._LOCK['path'] != path or not boot._LOCK['token'] or owner.get('token') != boot._LOCK['token']
                or owner.get('role') != 'server-transfer' or owner.get('pid') != os.getpid()):
            raise RuntimeError('Перенос не владеет данными агента')
        yield
        return
    from localharness import boot
    with ExitStack() as stack:
        try:
            stack.enter_context(boot.birth_custody(tree, maintenance=True))
        except boot.NativeLayoutError as exc:
            raise RuntimeError('Память занята. Нажми «Стоп», дождись остановки агента и повтори перенос.') from exc
        yield


@contextmanager
def _life_locks(tree):
    """Match forks_service._lease and Store, without importing the agent."""
    state = tree / 'memory/.state'
    with ExitStack() as stack:
        for leaf in ('forks.service.lock' if os.name == 'nt' else 'forks.service', 'forks2.lease'):
            handle = stack.enter_context((state / leaf).open('ab'))
            try:
                if os.name == 'nt':
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError('Останови все процессы записи памяти и повтори перенос.') from exc
        yield


def _snapshot(scan, data, temporary):
    """One SQLite snapshot, including committed WAL pages, never raw sidecars."""
    db = data / 'memory/.state/forks2.sqlite3'
    if not db.exists():  # a file reader after rollback need not have a projection
        return
    target = temporary / db.name
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro', uri=True)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    sidecars = {db.with_name(db.name + s) for s in ('-wal', '-shm', '-journal')}
    scan['files'] = [(target if path == db else path, arc) for path, arc in scan['files'] if path not in sidecars]


def export(config_path: Path, out: Path | None = None, *, preserve_phone_lease: bool = False,
           projects=(), program: Path | None = None) -> dict:
    """Собрать архив переноса. -> паспорт (он же лежит в архиве).

    `projects` — внешние папки, которые владелец решил взять с агентом: они едут внутрь
    его данных (`workspace/projects/<имя>`), ссылки на них переписываются туда же.
    """
    config_path = Path(config_path).resolve()
    cfg = _read_config(config_path)
    from localharness import life_storage, carry_scope
    selected = carry_scope.desktop_program(config_path, program)
    if selected:
        from localharness.portable_profile import rebase_program
        cfg = rebase_program(cfg, selected)
        # A manual downgrade does not necessarily rewrite installed.version.
        # The baseline for a code diff must match the selected extraction.
        cfg['installed'] = dict(cfg.get('installed') or {}, version=_install_version(selected, {}))
        data = carry_scope.configured_roots(config_path, cfg, program=selected)['data']
        if out is None:
            # The legacy main data tree contains desktop/; never include a
            # previous export in the next one or put secrets beside ~/Helene.
            folder = carry_scope.roster_root(config_path) / 'exports'
            if folder.resolve() != folder:
                raise ValueError('Папка экспорта не должна быть ссылкой.')
            out = folder / _archive_name(cfg)
    else:
        data = tree_of(config_path, cfg)
    program = selected or program or config_path.parent
    if not data.is_dir():
        raise SystemExit(f"папки данных нет: {data}")
    with ExitStack() as stack:
        mode = 'off'
        if life_storage.enrolled(data):
            stack.enter_context(_cold(data, transfer=preserve_phone_lease))
            stack.enter_context(_life_locks(data))
            roots = carry_scope.program_roots(config_path, cfg, program)
            mode = life_storage.check_portable(data, roots['code'], recover=True)
        return _export(config_path, cfg, data, mode, out, preserve_phone_lease, projects, program,
                       desktop_home=carry_scope.roster_root(config_path).parent if selected else None)


def _archive_name(cfg):
    agent = str((cfg.get("agent") or {}).get("name") or "agent").strip() or "agent"
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in agent).strip("-") or "agent"
    return f"helene-{safe}-{_stamp()}.zip"


def _export(config_path, cfg, data, mode, out, preserve_phone_lease, projects, program, *, desktop_home=None):
    from localharness.life_storage import require_unenrolled
    from localharness.carry_scope import home_exclusions
    life = mode != 'off'
    agent = str((cfg.get("agent") or {}).get("name") or "agent").strip() or "agent"
    if out is None:
        out = data.parent / _archive_name(cfg)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Ключи и вход едут внутри: без них агент на новом месте нем. Паспорт
    # говорит об этом поимённо, а не «в архиве могут быть секреты».
    secrets = [name for name, has in SECRET_SPOTS if has(cfg, data)]
    passport = {
        "schema": LIFE_SCHEMA if life else SCHEMA,
        "agent": agent,
        "owner": str((cfg.get("owner") or {}).get("name") or ""),
        "version": str((cfg.get("installed") or {}).get("version") or ""),
        "exported_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "platform": platform.platform(),
        "agent_mode": str(cfg.get("agent_mode") or ""),
        "data_git_head": _git_head(data),
        "secrets": secrets,
        "skipped": [*SKIP_PATHS, *home_exclusions(data),
                    "*.log в корне данных (журналы процессов этого компьютера)"],
        "files": 0,
        "bytes": 0,
        "inventory": "helene-inventory.json",
    }
    scan = _scan(data, projects, desktop_home=desktop_home) if desktop_home else _scan(data, projects)
    passport['skipped'].extend(scan.get('host_backups', ()))
    passport.update({"links": len(scan["links"]), "empty_dirs": len(scan["empty"]),
                     "not_carried": scan["left"], "projects": scan["projects"]})
    exported_cfg = {k: v for k, v in cfg.items()}
    files = 0
    total = 0
    tmp = out.with_suffix(out.suffix + ".part")
    git_temporary = tempfile.TemporaryDirectory(prefix='helene-carry-git-')
    try:
        if life:
            passport['life'] = mode
            _snapshot(scan, data, Path(git_temporary.name))
        code_git = _portable_git(scan, config_path, cfg, Path(git_temporary.name), program)
        from private_files import write_private
        write_private(tmp,b'')  # protection is verified BEFORE the ZIP receives secrets
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for src, arc in scan["files"]:
                zf.write(src, arc)
                files += 1
                total += src.stat().st_size
            for arc in scan["empty"]:
                zf.writestr(arc, b"")
            if scan["links"] or scan["left"]:
                zf.writestr(LINKS, json.dumps({"links": scan["links"], "left": scan["left"]},
                                              ensure_ascii=False, indent=1) + "\n")
            if scan["projects"]:
                arcs = {arc for _, arc in scan["files"]}
                note = f"data/{PROJECTS_DIR}/ПРОЕКТЫ-ПЕРЕНОСА.md"
                while note in arcs:
                    note = note[:-3] + "-1.md"
                lines = ["# Проекты, взятые с собой при переезде", "",
                         "Владелец выбрал эти папки; здесь их полные копии. Прежние пути на том "
                         "компьютере остались нетронутыми.", ""]
                lines += [f"- `{origin}` → `{place}`" for origin, place in scan["projects"].items()]
                zf.writestr(note, "\n".join(lines) + "\n")
            if code_git is not None:
                count = 0
                for current, _dirs, names in os.walk(code_git):
                    for name in names:
                        path = Path(current) / name
                        zf.write(path, "code/git/" + path.relative_to(code_git).as_posix())
                        count += 1
                passport["code_git"] = count
            # Only the cold, GUI-owned VPS transfer may hand over menu custody.
            # Ordinary Export deliberately excludes all live tunnel state.
            lease=data/'memory/.state/phone-access/telegram-menu.json'
            if preserve_phone_lease and lease.is_file():
                if _is_reparse(lease):raise ValueError('Linked phone-menu lease refused')
                raw=lease.read_bytes()
                if len(raw)>32768:raise ValueError('Phone-menu lease is too large')
                row=json.loads(raw);tg=cfg.get('telegram') or {}
                owner=str(int(tg.get('owner_id') or 0))
                identity=hashlib.sha256(f"{str(tg.get('bot_token') or '').strip()}:{owner}".encode()).hexdigest()
                if not isinstance(row,dict) or row.get('identity')!=identity:raise ValueError('Phone-menu lease belongs to another bot or owner')
                zf.writestr('data/memory/.state/phone-access/telegram-menu.json',raw)
                files+=1;total+=len(raw);passport['phone_menu_lease']=True
            from localharness.carry_voice import export as export_voice
            exported_cfg, voice_files, voice_bytes = export_voice(
                zf, data, cfg, program=program if desktop_home else config_path.parent)
            files += voice_files; total += voice_bytes
            passport["voice_samples"] = voice_files
            passport["files"] = files
            passport["bytes"] = total
            passport["code"] = _export_code(zf, config_path, cfg, program)
            zf.writestr(CONFIG_NAME, json.dumps(exported_cfg, ensure_ascii=False, indent=2) + "\n")
            zf.writestr(PASSPORT, json.dumps(passport, ensure_ascii=False, indent=2) + "\n")
        # Reopen the persisted central directory: Windows ZipInfo.from_file
        # retains an OS-spelled orig_filename until the archive is reopened.
        from localharness.carry_inventory import seal
        with zipfile.ZipFile(tmp, 'a', compression=zipfile.ZIP_DEFLATED) as zf:
            _check_life_members(zf, scan, life)
            passport['integrity'] = seal(zf)
        if not life:
            require_unenrolled(data)  # Enrollment could have started during the scan.
        os.replace(tmp, out)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        git_temporary.cleanup()
    passport["archive"] = str(out)
    passport["archive_bytes"] = out.stat().st_size
    return passport


def read_passport(archive: Path) -> dict:
    with zipfile.ZipFile(archive) as zf:
        return _passport(zf)


def _passport(zf):
    if PASSPORT not in zf.namelist():
        raise SystemExit(f"{zf.filename}: это не архив переноса Hélène — нет {PASSPORT}")
    passport = json.loads(zf.read(PASSPORT).decode("utf-8"))
    if passport.get("schema") not in (SCHEMA, LIFE_SCHEMA):
        raise SystemExit(f"{zf.filename}: схема {passport.get('schema')!r}, ждали {SCHEMA} или {LIFE_SCHEMA}")
    return passport


def merge_config(local: dict, carried: dict, *, local_relay=False) -> dict:
    """Слить: у архива — блоки агента, у места — блоки хоста (см. шапку)."""
    out = dict(local)
    for key in AGENT_KEYS:
        if key in carried:
            out[key] = carried[key]
    for key in HOST_KEYS:
        if key in local:
            out[key] = local[key]
    # Всё, чего место не знает и что не про хост, доезжает из архива.
    for key, value in carried.items():
        if key not in out and key not in HOST_KEYS:
            out[key] = value
    if local_relay and isinstance(out.get('relay'), dict):
        # A server or a previous extraction cannot appoint this PC's binary.
        relay = dict(out['relay'])
        relay.pop('executable', None)
        if (local.get('relay') or {}).get('executable'):
            relay['executable'] = local['relay']['executable']
        out['relay'] = relay
    return out


def _safe_member(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return bool(parts) and ".." not in parts and not name.startswith("/") and ":" not in parts[0]


def _import_links(data: Path, document: dict) -> dict:
    """Recreate links inside data/ after its files; a failure is named, never hidden."""
    created, failed = 0, []
    home = data.resolve()
    for row in document.get("links") or []:
        rel, target = str(row.get("path") or ""), str(row.get("target") or "")
        if not rel or not target or not _safe_member(rel) or not _safe_member(target):
            failed.append({"path": rel, "reason": "недопустимая ссылка в описи"})
            continue
        path, aim = data / rel, data / target
        try:
            if not path.parent.resolve().is_relative_to(home) or not aim.parent.resolve().is_relative_to(home):
                raise ValueError("ссылка выходит за пределы данных")
            if path.exists() or path.is_symlink():
                raise ValueError("на месте ссылки уже есть файл")
            _make_link(path, aim, bool(row.get("directory")))
            created += 1
        except (OSError, ValueError) as exc:
            failed.append({"path": rel, "target": target, "reason": str(exc)})
    return {"created": created, "failed": failed}


def _import_code_git(zf: zipfile.ZipFile, config_path: Path, local: dict, data: Path) -> dict:
    """The agent's code history: into the destination code folder if it has none."""
    names = [info for info in zf.infolist() if info.filename.startswith("code/git/") and not info.is_dir()]
    if not names:
        return {}
    from localharness.carry_scope import configured_roots, desktop_program
    code = configured_roots(config_path, local)["code"]
    target, note = code / ".git", "история кода восстановлена"
    if desktop_program(config_path):
        target = data / 'workspace' / f'code-git-{_stamp()}-{os.urandom(4).hex()}'
        note = 'история кода сохранена вне заменяемой программы в workspace/' + target.name
    elif target.exists() or target.is_symlink() or not code.is_dir():
        target = data / "workspace" / f"code-git-{_stamp()}"
        note = "у кода здесь уже своя история — прежняя сохранена в workspace/" + target.name
    for info in names:
        out = target / info.filename[len("code/git/"):]
        out.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(info) as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return {"files": len(names), "place": str(target), "note": note}


def _bindings(config, data, staged, stack, *, destination=None):
    """Explicit import may replace *one* desktop binding, never another profile's."""
    birth = config.with_name('kit-birth.json')
    if birth.exists():
        value = _read_config(birth)
        if (value.get('schema') != 1 or Path(value.get('tree', '')).resolve() != data.resolve()
                or value.get('state') not in ('complete', 'partial', 'prepared')):
            raise RuntimeError('Проверь незавершённое создание агента перед импортом.')
        prepared = value['state'] == 'prepared'
        if prepared:
            if value.get('source') != 'agents.create' or birth.with_suffix('.json.claim').exists():
                raise RuntimeError('Дождись завершения первого запуска перед импортом.')
            value = dict(value, state='complete')  # do not seed the imported agent
        if destination or prepared:
            yield birth, dict(value, tree=str(destination or data))
    root = config.parent
    if root.parent.name == 'agents':
        root = root.parent.parent
    marker = root / 'portable-program.json'
    if not marker.is_file():
        return
    from localharness.config_transaction import transaction
    stack.enter_context(transaction(marker))
    value = _read_config(marker)
    if value.get('format') != 'helene-portable-program.v1' or value.get('moving'):
        raise RuntimeError('Заверши перенос местной папки данных перед импортом.')
    name = config.relative_to(root).as_posix()
    profiles = value['profiles']
    prior = profiles.pop(name, None)
    identity = Path('memory/.control/profile-identity.json')
    if prior and _read_config(data / identity).get('id') != prior['id']:
        raise RuntimeError('Местная папка принадлежит другому профилю. Проверь путь перед импортом.')
    if (staged / identity).exists():
        incoming = _read_config(staged / identity)['id']
        if not incoming or any(row['id'] == incoming for row in profiles.values()):
            raise RuntimeError('Эта память уже привязана к другому агенту в программе.')
        profiles[name] = {'id': incoming, 'path': str(destination or data)}
    # Pre-identity archives get their first id from bind_program on next launch.
    yield marker, value


def import_(config_path: Path, archive: Path, *, keep_config: bool = False) -> dict:
    """Развернуть архив в место, на которое указывает `config_path`."""
    config_path = Path(config_path).resolve()
    archive = Path(archive).resolve()
    # Validate the complete archive before moving the current agent aside.
    # A CRC error or an invalid path must leave the existing installation usable.
    with ExitStack() as stack:
        zf = stack.enter_context(zipfile.ZipFile(archive))
        passport = _passport(zf)
        life = passport['schema'] == LIFE_SCHEMA
        from localharness.carry_inventory import verify
        integrity = verify(zf, required=life or bool(passport.get('inventory')))
        names = zf.namelist()
        if len(names) != len(set(names)) or any(not _safe_member(name) for name in names):
            raise ValueError('Архив переноса содержит повторяющиеся или недопустимые пути.')
        bad = zf.testzip()
        if bad: raise ValueError(f'Архив переноса повреждён: {bad}. Скачай или собери его заново.')
        carried_cfg = json.loads(zf.read(CONFIG_NAME).decode('utf-8'))
        if not isinstance(carried_cfg, dict): raise ValueError('В архиве нет корректных настроек агента.')
        links_doc = json.loads(zf.read(LINKS).decode('utf-8')) if LINKS in names else {}
        _check_life_members(zf, links_doc, life)
        from localharness import life_storage, carry_scope
        selected = carry_scope.desktop_program(config_path)
        if selected:
            from localharness.config_transaction import transaction
            from localharness.agents import _default_writer_lock
            stack.enter_context(_default_writer_lock(selected))
            stack.enter_context(transaction(config_path))
        if config_path.is_file():
            local = _read_config(config_path)
        elif life or selected:
            raise RuntimeError('Сначала настрой папку данных в этой установке Hélène.')
        else:
            local = {"mode": "local", "tree": "data", "code": "tree", "port": 8094}
        if (life or selected) and not local.get('tree'):
            raise RuntimeError('В местных настройках не указана папка данных.')
        if selected:
            from localharness.portable_profile import rebase_program
            local = rebase_program(local, selected)
        data = tree_of(config_path, local)
        code = carry_scope.configured_roots(config_path, local)['code']
        old_home = None
        if selected and data.resolve() == carry_scope.roster_root(config_path).parent:
            # The legacy main is also the parent of the roster, backups and
            # peers. Keep it intact; publish only the imported profile and
            # atomically switch its config pointer, including --keep-config.
            old_home = data
            folder = carry_scope.roster_root(config_path) / 'imports'
            if folder.resolve() != folder:
                raise ValueError('Папка импорта не должна быть ссылкой.')
            data = folder / os.urandom(12).hex() / 'data'
        elif config_path.is_relative_to(data.resolve()):
            raise ValueError('Папка данных содержит настройки. Нужен отдельный каталог для импорта.')
        receipt = {"passport": passport, "data": str(data), "backup": "", "config": str(config_path), "integrity": integrity}
        data.parent.mkdir(parents=True, exist_ok=True)
        temp = stack.enter_context(tempfile.TemporaryDirectory(dir=data.parent, prefix='.carry-'))
        staged = Path(temp) / 'data'
        staged.mkdir()
        written = 0
        # Extract from the verified handle, not a second open of the path.
        for info in zf.infolist():
            name = info.filename
            if name.casefold() == 'data/owner-stop.json':
                continue  # Old archives can contain the sender's Windows Stop.
            if info.is_dir():
                if name.startswith("data/") and name != "data/":
                    (staged / name[len("data/"):]).mkdir(parents=True, exist_ok=True)
                continue
            if not name.startswith("data/"):
                continue
            if name == "data/.helene-component-pins.json":
                receipt["ignored_host_component_pins"] = True
                continue
            target = staged / name[len("data/"): ]
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            written += 1
        if life:
            mode = life_storage.check_portable(staged, code)
            if mode == 'off' or mode != passport.get('life'):
                raise RuntimeError('Режим памяти не совпадает с паспортом переноса.')
        else:
            life_storage.require_unenrolled(staged)
        if old_home:
            stack.enter_context(_cold(old_home))
            with _life_locks(old_home):
                if life_storage.enrolled(old_home):
                    life_storage.check_portable(old_home, code, moving=False, recover=True)
            receipt['previous_data'] = str(old_home)
        bindings = list(_bindings(config_path, old_home or data, staged, stack,
                                  destination=data if old_home else None))
        latch = data / 'owner-stop.json'
        guarded = life or life_storage.enrolled(data) or bool(bindings) or os.path.lexists(latch)
        if not old_home and ((data.exists() and any(data.iterdir())) or bindings):
            stamp = _stamp()
            backup = data.with_name(f"{data.name}.before-{stamp}")
            if os.path.lexists(backup):
                # Multiple transfers within one second. Keep the existing
                # numeric suffix convention and never reuse a previous backup.
                backup = data.with_name(f"{data.name}.before-{stamp}-{int.from_bytes(os.urandom(8), 'big')}")
            if guarded:
                from localharness.boot import tree_lock_path
                stack.enter_context(_cold(data))
                tree_lock_path(staged).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(tree_lock_path(data), tree_lock_path(staged))
                # Windows cannot rename a directory containing open handles.
                # Hold the birth lease through publication; a new open file
                # also prevents the rename itself on Windows.
                with _life_locks(data):
                    if life_storage.enrolled(data):
                        life_storage.check_portable(data, code, moving=False, recover=True)
                    if os.name != 'nt':
                        os.rename(data, backup)
            if not guarded or os.name == 'nt':
                os.rename(data, backup)
            receipt['backup'] = str(backup)
        elif not old_home and data.exists():
            data.rmdir()
        # Publish one data tree and its local bindings together. Roll back
        # ordinary I/O failures before attempting optional code merges.
        from localharness.package_notice import write
        with ExitStack() as undo:
            if receipt['backup']:
                def restore():
                    # A shortcut can recreate the directory solely for Stop
                    # between the two renames, including during rollback. The
                    # previous profile wins, but with that newer generation.
                    while True:
                        try:
                            os.rename(backup, data)
                            return
                        except OSError:
                            if not (data.is_dir() and not _is_reparse(data) and list(data.iterdir()) == [latch]
                                    and latch.is_file() and not _is_reparse(latch)):
                                raise
                        # Keep the entire displaced directory outside temporary
                        # storage. Another Stop may arrive during this very
                        # handoff: only retry on a new Stop-only directory.
                        displaced = backup.with_name(backup.name + '.stop-' + os.urandom(8).hex())
                        os.rename(data, displaced)
                        try:
                            from localharness.private_files import write_private
                            write_private(backup/latch.name, (displaced/latch.name).read_bytes())
                        except OSError:
                            if not os.path.lexists(data):
                                os.rename(displaced, data)
                            raise
                undo.callback(restore)
                # Stop does not wait on a transfer lease. Sample only AFTER
                # detaching the old directory, never from the still-live path.
                previous_stop = backup / latch.name
                if os.path.lexists(previous_stop):
                    if _is_reparse(previous_stop) or not previous_stop.is_file():
                        raise RuntimeError('Invalid local Stop record')
                    from localharness.private_files import write_private
                    write_private(staged / latch.name, previous_stop.read_bytes())
            def unpublish():
                os.rename(data, staged)
                # A Stop pressed during config publication wins on rollback.
                # Both trees are on this volume; do not write over the live path.
                if (staged/latch.name).is_file():
                    if receipt['backup']:
                        os.replace(staged/latch.name, backup/latch.name)
                    else:
                        data.mkdir(exist_ok=True)
                        if not os.path.lexists(latch):
                            os.rename(staged/latch.name, latch)
            os.rename(staged, data)
            undo.callback(unpublish)
            for path, value in bindings:
                prior = _read_config(path)
                write(path, value)
                undo.callback(write, path, prior)
            receipt['config_merged'] = bool(not keep_config and carried_cfg)
            if receipt['config_merged'] or old_home:
                merged = (merge_config(local, carried_cfg, local_relay=bool(selected))
                          if receipt['config_merged'] else dict(local))
                if old_home:
                    merged['tree'] = str(data)
                if selected:
                    merged = rebase_program(merged, selected)
                receipt['agent'] = str((merged.get('agent') or {}).get('name') or '')
                _write_config(config_path, merged)
            undo.pop_all()
        if receipt['backup'] and guarded:
            tree_lock_path(backup).unlink()
        try:
            receipt["code"] = _import_code(zf, selected or config_path.parent, data, life=life)
        except Exception as exc:                  # данные уже на месте — не отказ всего переноса
            receipt["code"] = {"note": f"правки кода не легли: {type(exc).__name__}: {exc}"}
        receipt["code_git"] = _import_code_git(zf, config_path, local, data)
        receipt["files"] = written
        receipt["links"] = _import_links(data, links_doc)
        receipt["not_carried"] = list(links_doc.get("left") or passport.get("not_carried") or [])
        receipt["projects"] = dict(passport.get("projects") or {})
    return receipt


def _print_passport(p: dict) -> None:
    print(f"агент: {p.get('agent')} (владелец {p.get('owner') or '—'}), версия {p.get('version') or '—'}")
    print(f"откуда: {p.get('host')} · {p.get('platform')} · режим {p.get('agent_mode') or '—'}")
    print(f"снимок данных: git {p.get('data_git_head') or 'нет'} · файлов {p.get('files')} · "
          f"{(p.get('bytes') or 0) / 1e6:.1f} МБ")
    code = p.get("code") or {}
    if code.get("whole"):
        print("правки кода: сравнить было не с чем — едет весь прежний код")
    elif "edited" in code:
        print(f"правки агента в коде: {code['edited']} файл(ов)")
    elif code.get("note"):
        print(f"правки кода: {code['note']}")
    if p.get("secrets"):
        print("⚠ в архиве секреты: " + "; ".join(p["secrets"]))
        print("  архив — не для пересылки посторонним")


def _cli_config(raw):
    from localharness import desktop_layout
    program = Path(__file__).resolve().parents[2]
    if not desktop_layout.portable(program):
        return Path(raw)
    from localharness.first_start import plain
    root = plain(desktop_layout.state(program))
    # Older help text gave the config relative to the application root.
    path = plain(Path(raw).absolute())
    if raw == 'helene.json' or path == program/'helene.json':
        path = plain(root/'helene.json')
    if (path.name != 'helene.json' or not path.is_file()
            or not (path.parent == root or path.parent.parent == root/'agents')):
        raise ValueError('Select an existing Hélène desktop agent configuration')
    return path


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(description="перенос агента Hélène одним архивом")
    sub = parser.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("export", help="собрать архив из этой установки")
    ex.add_argument("--config", required=True)
    ex.add_argument("--out", default="")
    im = sub.add_parser("import", help="развернуть архив в эту установку")
    im.add_argument("--config", required=True)
    im.add_argument("--archive", required=True)
    im.add_argument("--keep-config", action="store_true",
                    help="не сливать helene.json из архива (только данные)")
    sh = sub.add_parser("show", help="паспорт архива")
    sh.add_argument("archive")
    args = parser.parse_args(argv)
    if args.cmd == "export":
        passport = export(_cli_config(args.config), Path(args.out) if args.out else None)
        # Человеку — фраза, машине — строка. ⚠ Раньше окно и установщик доставали
        # путь к архиву, отрезая от этой фразы префикс «архив: »: один перевод
        # интерфейса — и успешный экспорт показывался бы человеку провалом,
        # хотя архив лежит на диске готовый. Хуже исхода нет: агента экспортируют
        # перед переустановкой.
        print(f"архив: {passport['archive']} ({passport['archive_bytes'] / 1e6:.1f} МБ)")
        print("carry-export " + json.dumps(
            {"archive": str(passport["archive"]), "bytes": int(passport["archive_bytes"])},
            ensure_ascii=False))
        _print_passport(passport)
        return 0
    if args.cmd == "show":
        _print_passport(read_passport(Path(args.archive)))
        return 0
    receipt = import_(_cli_config(args.config), Path(args.archive), keep_config=args.keep_config)
    _print_passport(receipt["passport"])
    print(f"развёрнуто в {receipt['data']}: файлов {receipt['files']}")
    code = receipt.get("code") or {}
    if code.get("summary") or code.get("note"):
        print("код агента: " + str(code.get("summary") or code.get("note"))
              + (f"; материалы — data/{code['folder']}" if code.get("folder") else ""))
    if receipt["backup"]:
        print(f"прежние данные: {receipt['backup']} (не удалены)")
    elif receipt.get('previous_data'):
        print(f"прежние данные оставлены на месте: {receipt['previous_data']}")
    print("конфиг: " + ("слит — блоки агента из архива, блоки хоста местные"
                        if receipt["config_merged"] else "не тронут"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
