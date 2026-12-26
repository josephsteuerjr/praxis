"""Agent-owned skill metadata and situation-specific resident guidance.

The Markdown skill body stays on demand. ``soul/skills/<slug>/resident.md`` is the
short guidance loaded after VOICE, and ``skill.json`` beside it records its purpose,
action trigger and situations. A legacy resident without metadata remains resident
in every turn.

Situations are facts, not a model classifier: ``chat`` (direct conversation),
``group`` (public room), ``work`` (task/coding window) and ``wake`` (heartbeat or
self-scheduled wake). ``always`` includes a short rule everywhere. The agent chooses
the domains when writing a skill; code only selects the current one.

The resident text is visible to every audience in that situation, so private material
does not belong there. Symlinks are not followed, malformed metadata disables only
that resident, and no read failure may break a turn. ``PRAXIS_RESIDENT_SKILLS_MAX``
keeps its old meaning: 0 is unlimited and overflow names the whole omitted entry
instead of cutting it in the middle.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import frame_language

RESIDENT_NAME = "resident.md"
METADATA_NAME = "skill.json"
METADATA_SCHEMA = "praxis.skill.v1"
DOMAINS = ("chat", "group", "work", "wake")
DOMAIN_ALIASES = (*DOMAINS, "always")
DEFAULT_MAX_CHARS = 0
ENV_MAX = "PRAXIS_RESIDENT_SKILLS_MAX"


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


def situation(ctx=None, *, kind: str = "") -> str:
    """The actual run/channel situation; direct calls default to an ordinary chat."""
    run_kind = str(kind or "").strip()
    forge_task = False
    if not run_kind:
        try:
            import run_context
            current = run_context.current_run()
            run_kind = str(getattr(current, "kind", "") or "")
            forge_task = bool(getattr(current, "forge_task_id", ""))
        except Exception:
            run_kind = ""
    if run_kind in {"heartbeat", "wake"}:
        return "wake"
    if forge_task or run_kind in {"task_window", "coding_window", "forge_event", "lookaround"}:
        return "work"
    if ctx is not None and not bool(getattr(ctx, "is_dm", True)):
        return "group"
    return "chat"


def validate_metadata(data: dict) -> dict:
    """Validate authored metadata before any file is changed."""
    if not isinstance(data, dict) or data.get("schema") != METADATA_SCHEMA:
        raise ValueError("schema")
    result = {}
    for key in ("purpose", "trigger"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
            raise ValueError(key)
        result[key] = value.strip()
    domains = data.get("domains")
    if (not isinstance(domains, list)
            or any(not isinstance(value, str) or value not in DOMAIN_ALIASES for value in domains)
            or len(set(domains)) != len(domains)
            or ("always" in domains and len(domains) != 1)):
        raise ValueError("domains")
    result["domains"] = list(domains)
    result["schema"] = METADATA_SCHEMA
    return result


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def metadata(folder: Path) -> dict:
    """Read one skill's metadata; absent legacy metadata means ``always``."""
    folder = Path(folder)
    path = folder / METADATA_NAME
    try:
        if any(_linked(p) for p in (folder.parent.parent, folder.parent, folder, path)):
            raise ValueError("symlink")
        try:
            path.lstat()
        except FileNotFoundError:
            return {"purpose": "", "trigger": "", "domains": ["always"], "legacy": True}
        if not path.is_file():
            raise ValueError("not_a_file")
        data = json.loads(path.read_text(encoding="utf-8"))
        return validate_metadata(data)
    except (OSError, ValueError, RecursionError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc) else type(exc).__name__
        return {"error": f"metadata:{reason}", "domains": []}


def _skill_dirs(skills_dir: Path) -> list[Path]:
    try:
        skills_dir = Path(skills_dir)
        if _linked(skills_dir.parent) or _linked(skills_dir):
            return []
        dirs = [p for p in skills_dir.iterdir() if not p.name.startswith(".")
                and not _linked(p) and p.is_dir()]
    except OSError:
        return []
    return sorted(dirs, key=lambda p: (p.name.casefold(), p.name))


def entries(skills_dir: Path, *, include_kit: bool = True) -> list[dict]:
    """Все найденные постоянные части, в порядке персоны.

    Строка: slug, адрес, текст (без хвостовых пробелов), есть ли файл навыка рядом,
    материалы папки и причина отказа, если файл не прочитан."""
    skills_dir = Path(skills_dir)
    rows: list[dict] = []
    for folder in _skill_dirs(skills_dir):
        path = folder / RESIDENT_NAME
        meta = metadata(folder)
        if folder.name.startswith("_") and meta.get("legacy"):
            continue
        skill_file = skills_dir / f"{folder.name}.md"
        row = {"slug": folder.name,
               "path": f"soul/skills/{folder.name}/{RESIDENT_NAME}",
               "skill_file": not _linked(skill_file) and skill_file.is_file(),
               "text": "", "refused": "", "domains": meta.get("domains", []),
               "purpose": meta.get("purpose", ""), "trigger": meta.get("trigger", "")}
        if meta.get("legacy"):
            row["legacy"] = True
        try:
            if not _linked(path) and not path.exists():
                continue
            if meta.get("error"):
                row["refused"] = meta["error"]
            elif _linked(path):
                row["refused"] = "symlink"
            elif not path.is_file():
                row["refused"] = "not_a_file"
            else:
                row["text"] = path.read_text(
                    encoding="utf-8", errors="ignore" if meta.get("legacy") else "strict").rstrip()
            row["materials"] = sorted(
                p.name for p in folder.iterdir()
                if p.name not in {RESIDENT_NAME, METADATA_NAME} and not p.name.startswith(".")
                and not _linked(p) and p.is_file())
        except (OSError, UnicodeError) as exc:
            row["refused"] = type(exc).__name__
            row["text"] = ""
            row.setdefault("materials", [])
        if not row["text"] and not row["refused"]:
            continue  # пустой файл = постоянной части нет
        rows.append(row)
    # An exact shipped resident is product text even after first birth copied
    # it into the home. Select its translated edition in memory only. A changed
    # or deliberately empty personal resident remains authoritative.
    if include_kit:
        root = os.environ.get('HELENE_SKILLS_KIT_ROOT', '')
        own = next((row for row in rows if row['slug'] == 'living-prose'), None)
        if root and own and own['text'] and not own['refused']:
            shipped = []
            for lang in frame_language.LANGUAGES:
                candidate = Path(root) / ('soul' if lang == 'ru' else f'soul.{lang}') / 'skills/living-prose/resident.md'
                try:
                    if any(_linked(p) for p in (candidate.parents[2], candidate.parents[1], candidate.parent, candidate)):
                        continue
                    shipped.append(candidate.read_text(encoding='utf-8').rstrip())
                except (OSError, UnicodeError):
                    continue
            if own['text'] in shipped:
                translated = _kit_entry(root, frame_language.language())
                if translated:
                    # Translate shipped prose, never replace a home's authored visibility policy.
                    if not own.get('legacy'):
                        translated.update({key: own[key] for key in ('purpose', 'trigger', 'domains')})
                        translated.pop('legacy', None)
                    translated['home_path'] = own['path']
                    rows[rows.index(own)] = translated
    # The optional product feature works on upgrades without installing text
    # into an existing authored soul. Any personal file/folder takes priority,
    # including an intentionally empty resident file. Only this stock feature
    # can fall back to the packaged kit, never arbitrary private skills.
    if include_kit and not (skills_dir / 'living-prose.md').exists() and not (skills_dir / 'living-prose').exists():
        root = os.environ.get('HELENE_SKILLS_KIT_ROOT', '')
        if root:
            translated = _kit_entry(root, frame_language.language())
            if translated:
                rows.append(translated)
    rows.sort(key=lambda row: (row['slug'].casefold(), row['slug']))
    return rows


def _kit_entry(root: str, language: str) -> dict | None:
    selected = Path(root) / ('soul' if language == 'ru' else f'soul.{language}') / 'skills'
    for row in entries(selected, include_kit=False):
        if row['slug'] == 'living-prose':
            row['source'] = 'kit'
            row['path'] = f"kit://{selected.parent.name}/skills/living-prose/resident.md"
            row['skill_path'] = f"kit://{selected.parent.name}/skills/living-prose.md"
            return row
    return None


def _source_line(row: dict) -> str:
    slug = row["slug"]
    if row.get('source') == 'kit':
        return frame_language.text('resident.kit_source', path=row['path'])
    if row["skill_file"]:
        return frame_language.text('resident.source', path=row['path'], slug=slug)
    return frame_language.text('resident.no_skill', path=row['path'], slug=slug)


def render(skills_dir: Path, *, limit: int | None = None,
           domain: str | None = None, ctx=None, exclude: str = "") -> tuple[str, list[dict]]:
    """Resident text for one factual situation plus an inclusion report for every resident."""
    try:
        rows = entries(skills_dir)
    except Exception:
        return "", []
    selected_domain = situation(ctx) if domain is None else str(domain)
    cap = max_chars() if limit is None else max(0, int(limit))
    blocks: list[str] = []
    used = 0
    for row in rows:
        if exclude and row["slug"].casefold() == exclude.casefold():
            continue
        row["chars"] = len(row["text"])
        row["in_frame"] = False
        row["situation"] = selected_domain
        domains = row.get("domains") or []
        if "always" not in domains and selected_domain not in domains:
            continue
        if row['slug'] == 'living-prose' and not frame_language.living_prose_enabled():
            row['disabled'] = True
            continue
        if row["refused"]:
            blocks.append(frame_language.text('resident.unreadable', slug=row['slug'],
                          reason=row['refused'], path=row['path']))
            continue
        block = row["text"] + "\n" + _source_line(row)
        if cap and used + len(block) > cap:
            blocks.append(frame_language.text('resident.over_cap', slug=row['slug'],
                          chars=row['chars'], cap=cap, env=ENV_MAX, path=row['path']))
            continue
        used += len(block)
        row["in_frame"] = True
        blocks.append(block)
    return "\n\n".join(blocks), rows


def fingerprint(skills_dir: Path) -> str:
    """Отпечаток для кэша возможностей: появление, правка и удаление постоянной части."""
    parts = [frame_language.fingerprint(), situation()]
    for folder in _skill_dirs(skills_dir):
        path = folder / RESIDENT_NAME
        found = False
        for file in (path, folder / METADATA_NAME):
            try:
                st = file.lstat()
            except OSError:
                continue
            found = True
            parts.append(f"{folder.name}/{file.name}:{st.st_mtime_ns}:{st.st_size}")
        if not found:
            continue
        try:
            parts.append(str(folder.stat().st_mtime_ns))
        except OSError:
            pass
    root = os.environ.get('HELENE_SKILLS_KIT_ROOT', '')
    if root:
        # Every stock edition participates in recognizing an untouched home
        # copy; a change to any edition can alter that decision.
        for lang in frame_language.LANGUAGES:
            path = Path(root) / ('soul' if lang == 'ru' else f'soul.{lang}') / 'skills/living-prose/resident.md'
            try:
                st = path.stat()
                parts.append(f'kit:{path}:{st.st_mtime_ns}:{st.st_size}:{path.parent.stat().st_mtime_ns}')
            except OSError:
                parts.append(f'kit-missing:{path}')
    return ",".join(parts)
