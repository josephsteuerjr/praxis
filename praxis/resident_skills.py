"""Постоянные части навыков для соответствующего домена хода.

В каждом ходе через self_wake_library стоят полный CODEMAP.md и полный по диску
указатель навыков с авторскими назначениями из INDEX.md. Полные тексты навыков
открываются по требованию через `fs_read`, а не занимают каждый кадр.
Подходящая постоянная часть из soul/skills/<slug>/resident.md стоит после VOICE.
Остальные материалы папки навыка открываются по потребности.

Правила (каждое проверено тестом `test_resident_skills_1411`):

- порядок — по slug (casefold, затем байты имени): персона детерминирована байт-в-байт;
- нет файла или он пуст — постоянной части нет, секция объявляется отсутствующей;
- ссылки (symlink) не читаются: в персону попадает только то, что лежит в её `soul/`;
- общий потолок `PRAXIS_RESIDENT_SKILLS_MAX` (по умолчанию `0` — без потолка).
  Текст, который не помещается, НЕ режется посередине: на его месте одна строка с
  адресом и размером. Молчаливой обрезки нет — тот же закон, что у тела INDEX;
- без skill.json действует прежний always. Авторские домены ограничивают
  ситуации показа, а не доступ и полномочия;
- файлы — её. Правка `resident.md` меняет персону со следующего хода; это граница кэша
  того же рода, что правка VOICE, и обещания сохранить кэш через неё нет.

Модуль ничего не пишет и никогда не бросает: отказ чтения превращается в пустую часть и
в строку отчёта, а не в несобранный кадр.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

RESIDENT_NAME = "resident.md"
METADATA_NAME = "skill.json"
METADATA_SCHEMA = "praxis.skill.v1"
DOMAINS = ("chat", "group", "work", "wake", "always")
DEFAULT_MAX_CHARS = 0
ENV_MAX = "PRAXIS_RESIDENT_SKILLS_MAX"


def situation(ctx=None) -> str:
    import run_context

    current = run_context.current_run()
    kind = getattr(current, "kind", "")
    if kind in {"wake", "heartbeat"}:
        return "wake"
    if kind in {"task_window", "coding_window", "forge_event", "lookaround"} or (
        getattr(current, "forge_task_id", "")
    ):
        return "work"
    return "group" if ctx is not None and not ctx.is_dm else "chat"


def validate_metadata(data: dict) -> dict:
    if not isinstance(data, dict) or data.get("schema") != METADATA_SCHEMA:
        raise ValueError("schema")
    values = {}
    for key in ("purpose", "trigger"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
            raise ValueError(key)
        values[key] = value.strip()
    domains = data.get("domains")
    if (not isinstance(domains, list)
            or any(not isinstance(domain, str) or domain not in DOMAINS for domain in domains)
            or len(domains) != len(set(domains))
            or ("always" in domains and len(domains) != 1)):
        raise ValueError("domains")
    return {"schema": METADATA_SCHEMA, **values, "domains": list(domains)}


def metadata(folder: Path) -> dict:
    path = folder / METADATA_NAME
    try:
        if folder.is_symlink() or path.is_symlink():
            return {"error": "metadata:symlink", "domains": []}
        try:
            path.lstat()
        except FileNotFoundError:
            return {"domains": ["always"], "legacy": True}
        if not path.is_file():
            return {"error": "metadata:not_a_file", "domains": []}
        return validate_metadata(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        return {"error": f"metadata:{type(exc).__name__}", "domains": []}


def max_chars() -> int:
    """Потолок суммы постоянных частей. `0` — без потолка; мусор — умолчание."""
    raw = (os.environ.get(ENV_MAX) or "").strip()
    if not raw:
        return DEFAULT_MAX_CHARS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_CHARS
    return value if value >= 0 else DEFAULT_MAX_CHARS


def _skill_dirs(skills_dir: Path) -> list[Path]:
    skills_dir = Path(skills_dir)
    if skills_dir.is_symlink() or skills_dir.parent.is_symlink():
        return []
    try:
        dirs = [p for p in skills_dir.iterdir() if not p.name.startswith(".")
                and (p.is_symlink() or p.is_dir())
                and (not p.name.startswith("_")
                     or (not p.is_symlink() and (p / METADATA_NAME).is_file()))]
    except OSError:
        return []
    return sorted(dirs, key=lambda p: (p.name.casefold(), p.name))


def entries(skills_dir: Path) -> list[dict]:
    """Все найденные постоянные части, в порядке персоны.

    Строка: slug, адрес, текст (без хвостовых пробелов), есть ли файл навыка рядом,
    материалы папки и причина отказа, если файл не прочитан."""
    skills_dir = Path(skills_dir)
    rows: list[dict] = []
    for folder in _skill_dirs(skills_dir):
        path = folder / RESIDENT_NAME
        skill_path = skills_dir / f"{folder.name}.md"
        row = {"slug": folder.name,
               "path": f"soul/skills/{folder.name}/{RESIDENT_NAME}",
               "skill_file": not skill_path.is_symlink() and skill_path.is_file(),
               "text": "", "refused": ""}
        try:
            if folder.is_symlink():
                row["refused"] = "symlink"
                row["materials"] = []
            else:
                if not path.exists() and not path.is_symlink():
                    continue
                if path.is_symlink():
                    row["refused"] = "symlink"
                elif not path.is_file():
                    row["refused"] = "not_a_file"
                else:
                    policy = metadata(folder)
                    row["domains"] = policy["domains"]
                    if policy.get("error"):
                        row["refused"] = policy["error"]
                    else:
                        row["text"] = path.read_text(
                            encoding="utf-8", errors="ignore" if policy.get("legacy") else "strict",
                        ).rstrip()
                row["materials"] = sorted(
                    p.name for p in folder.iterdir()
                    if p.name not in {RESIDENT_NAME, METADATA_NAME} and not p.name.startswith(".")
                    and not p.is_symlink() and p.is_file())
        except (OSError, UnicodeError) as exc:
            row["refused"] = type(exc).__name__
            row["text"] = ""
            row.setdefault("materials", [])
        if not row["text"] and not row["refused"]:
            continue  # пустой файл = постоянной части нет
        rows.append(row)
    return rows


def _source_line(row: dict) -> str:
    slug = row["slug"]
    if row["skill_file"]:
        return (f"[из: {row['path']} · навык по требованию: "
                f"soul/skills/{slug}.md]")
    return f"[из: {row['path']} · файла навыка soul/skills/{slug}.md нет]"


def render(skills_dir: Path, *, limit: int | None = None,
           domain: str = "chat", exclude: str = "") -> tuple[str, list[dict]]:
    """Текст постоянных навыков для персоны и отчёт о каждом.

    Возвращает ("", rows), когда показать нечего. В отчёте у каждой строки поле
    `in_frame`: стоит ли её текст в кадре, и `chars` — его длина."""
    try:
        rows = entries(skills_dir)
    except Exception:
        return "", []
    cap = max_chars() if limit is None else max(0, int(limit))
    blocks: list[str] = []
    used = 0
    for row in rows:
        row["chars"] = len(row["text"])
        row["in_frame"] = False
        if exclude and row["slug"] == exclude:
            row["refused"] = "прерванная запись"
            continue
        if row["refused"]:
            blocks.append(f"⚠ Постоянная часть навыка «{row['slug']}» не прочитана "
                          f"({row['refused']}): {row['path']}")
            continue
        if "always" not in row["domains"] and domain not in row["domains"]:
            continue
        block = row["text"] + "\n" + _source_line(row)
        if cap and used + len(block) > cap:
            blocks.append(f"⚠ Постоянная часть навыка «{row['slug']}» ({row['chars']} знаков) "
                          f"не поместилась в потолок постоянных навыков ({cap} знаков, "
                          f"{ENV_MAX}) и в кадре не показана; текст: {row['path']}")
            continue
        used += len(block)
        row["in_frame"] = True
        blocks.append(block)
    return "\n\n".join(blocks), rows


def fingerprint(skills_dir: Path) -> str:
    """Отпечаток для кэша возможностей: появление, правка и удаление постоянной части."""
    parts = []
    for folder in _skill_dirs(skills_dir):
        if folder.is_symlink():
            continue
        for name in (RESIDENT_NAME, METADATA_NAME):
            try:
                st = (folder / name).lstat()
            except OSError:
                continue
            parts.append(f"{folder.name}/{name}:{st.st_mtime_ns}:{st.st_size}")
    return ",".join(parts)
