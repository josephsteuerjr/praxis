"""Disk-complete skill catalog with short authored descriptions and on-demand sources."""
from __future__ import annotations

import re
from pathlib import Path

import resident_skills

NO_PURPOSE = "назначение не написано"
_TABLE = re.compile(r"^\|\s*\[[^\]]+\]\(([^)]+)\)\s*\|\s*([^|]+)\|", re.M)
_BULLET = re.compile(r"^-\s*\[[^\]]+\]\(([^)]+)\)(?:\s*[—–-]\s*(.*))?$", re.M)


def _descriptions(index: Path) -> tuple[dict[str, str], set[str], str]:
    described: dict[str, str] = {}
    named: set[str] = set()
    try:
        if index.is_symlink():
            return described, named, "symlink"
        text = index.read_text(encoding="utf-8", errors="ignore")
    except FileNotFoundError:
        return described, named, "missing"
    except OSError as exc:
        return described, named, type(exc).__name__
    for pattern in (_TABLE, _BULLET):
        for match in pattern.finditer(text):
            slug = str(match.group(1) or "").rsplit("/", 1)[-1].removesuffix(".md").strip()
            if not slug:
                continue
            named.add(slug)
            line = str(match.group(2) or "").strip()
            if line and slug not in described:
                described[slug] = line
    return described, named, ""


def _scan(skills_dir: Path) -> tuple[list[dict], str, str]:
    """Return rows plus explicit directory/INDEX failure states."""
    skills_dir = Path(skills_dir)
    if skills_dir.is_symlink() or skills_dir.parent.is_symlink():
        return [], "linked_root", ""
    described, named, index_status = _descriptions(skills_dir / "INDEX.md")
    try:
        paths = sorted((path for path in skills_dir.iterdir()
                        if path.suffix == ".md" and path.name != "INDEX.md"
                        and (path.is_symlink() or path.is_file())),
                       key=lambda path: path.name)
    except OSError as exc:
        # Do not turn an inventory failure into false "missing file" orphans.
        return [], type(exc).__name__, index_status
    on_disk = {path.stem for path in paths}
    out = []
    for path in paths:
        line = described.get(path.stem) or NO_PURPOSE
        row = {"name": path.stem, "line": line}
        if path.is_symlink():
            row["line"] = "⚠ ссылка не читается; открыть самостоятельный файл можно после замены symlink"
        else:
            folder = skills_dir / path.stem
            policy = resident_skills.metadata(folder)
            if policy.get("error"):
                row["metadata_error"] = policy["error"]
            elif not policy.get("legacy"):
                row.update(line=policy["purpose"], trigger=policy["trigger"], domains=policy["domains"])
                resident = folder / resident_skills.RESIDENT_NAME
                try:
                    if (not resident.is_symlink() and resident.is_file()
                            and resident.read_text(encoding="utf-8").strip()):
                        row["resident_domains"] = policy["domains"]
                except (OSError, UnicodeError):
                    row["metadata_error"] = "постоянная часть не прочитана"
        out.append(row)
    for slug in sorted(named - on_disk):
        out.append({"name": slug, "line": "⚠ назван в индексе, но файла нет", "orphan": True})
    return out, "", index_status


def entries(skills_dir: Path) -> list[dict]:
    """Every visible on-disk skill is present, even without a usable INDEX row."""
    rows, _, _ = _scan(skills_dir)
    return rows


def render(skills_dir: Path) -> str:
    """A compact locator, never the full text of every skill."""
    rows, directory_error, index_status = _scan(skills_dir)
    structured = any("trigger" in row for row in rows)
    if directory_error == "linked_root":
        availability = "Каталог навыков связан ссылкой; INDEX.md и файлы не читаются."
    elif directory_error:
        availability = "Каталог навыков не читается; полнота списка не подтверждена."
    elif not index_status:
        availability = ("Авторские назначения берутся из skill.json и INDEX.md."
                        if structured
                        else "INDEX.md даёт короткие авторские назначения.")
    elif index_status == "missing":
        availability = "INDEX.md недоступен; список всё равно собран с диска."
    elif index_status == "symlink":
        availability = "INDEX.md — ссылка и не читается; список собран с диска."
    else:
        availability = (f"INDEX.md не прочитан ({index_status}); "
                        "список всё равно собран с диска.")
    lines = [
        "[Skill catalog — полные тексты по требованию]",
        "Это указатель, а не полный текст всех навыков. Когда нужна процедура, прочитай "
        "точный путь через `fs_read`; не выдумывай содержимое по названию. Постоянные "
        + ("`resident.md` для домена хода стоят в персоне отдельно."
         if structured
         else "`resident.md` уже стоят в персоне отдельно и здесь не дублируются."),
        availability,
        "",
    ]
    for row in rows:
        name = str(row["name"]).replace("\r", " ").replace("\n", " ")
        line = str(row["line"]).replace("\r", " ").replace("\n", " ")
        if "trigger" in row:
            domains = ", ".join(row.get("resident_domains", ())) or "выключена"
            line += f" · читать, когда: {row['trigger']} · резидентность: {domains}"
        if row.get("metadata_error"):
            line += f" · ⚠ {row['metadata_error']}"
        lines.append(f"- `soul/skills/{name}.md` — {line}")
    if directory_error == "linked_root":
        lines.append("- связанный каталог навыков не читается")
    elif directory_error:
        lines.append(f"- ⚠ каталог навыков не прочитан ({directory_error}); "
                     "полнота списка не подтверждена")
    elif not rows:
        lines.append("- файлов навыков не найдено")
    return "\n".join(lines)
