"""A short working map and the disk-complete skill catalog for every Praxis turn."""
from pathlib import Path

import skill_catalog
import resident_skills
import skill_writer


def _document(path: Path, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        return f'[{label} — unavailable: expected a regular file]'
    try:
        content = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        return f'[{label} — unreadable: {type(exc).__name__}]'
    return f'[{label}]\n{content}'


def render(base: Path, skills: Path) -> str:
    """Keep the full body map and catalog fresh; read full skills only on demand."""
    parts = [_document(base / 'CODEMAP.md', 'CODEMAP.md')]
    if skills.is_symlink() or skills.parent.is_symlink():
        parts.append('[soul/skills — linked directory; catalog is not read through it]')
    else:
        parts.append(skill_catalog.render(skills))
    return ('\n\n---\nMy working code map and active skill catalog '
            '(full skills are read on demand)\n\n' + '\n\n'.join(parts))


def frame(base: Path, skills: Path, ctx=None) -> tuple[str, str]:
    """Take a consistent resident and catalog snapshot for the current turn."""
    with skill_writer.reading(base / "memory" / ".state") as pending:
        resident, _ = resident_skills.render(
            skills, domain=resident_skills.situation(ctx), exclude=pending.slug,
        ) if pending.slug is not None else ("", [])
        library = render(base, skills)
        if pending.notice:
            library += "\n\n" + pending.notice
        return resident, library
