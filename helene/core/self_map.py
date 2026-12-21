"""The agent's own library in every turn: the map of this body and the skill catalog.

Praxis keeps her full working map and a disk-complete skill catalog in the stable persona of every
turn, and reads a full skill only when a procedure is needed (her context-library, live since
1 December 2026). Until 3 December 2026 the edition had two lines about skills in its constitution
and a skill pointer only in the owner's private chat. The owner's word of that day: the agent's
awareness of itself on Hélène is to be as close to Praxis as possible.

What this module is not: it does not read a skill body, decide anything for the agent, or claim a
path exists. The map is catalogued product text in all four frame languages; the catalog is read
from disk on every build, so a skill that appears or vanishes is reflected in the next turn.

Nothing here may break a turn (adversarial review of 3 December 2026: before the guard, a catalog
older than this code or an unreadable skills folder would have failed every turn of every
audience). The map sections that the catalog of this tree has are shown; a section it lacks is
named in the log and left out. A skills folder that is missing leaves the map whole; an unreadable
one is named in the log and left out; a corrupt or changing INDEX is named to the model instead of
being passed off as confirmed; a linked INDEX is never read through.

The owner can switch the whole library off (`PRAXIS_SELF_LIBRARY=off`, helene.json → env).
`test_self_map_0312` keeps every code path named in the map equal to the composed tree.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import frame_language

log = logging.getLogger(__name__)

#: The owner's off switch for the library; the product default is on.
LEVER = "PRAXIS_SELF_LIBRARY"

#: The map, in reading order. Each key is one reviewed four-language catalog entry.
SECTIONS = (
    "selfmap.read",      # how to read the map, where code and data live
    "selfmap.turn",      # one turn from trigger to the delivered word
    "selfmap.frame",     # how the context of a turn is assembled
    "selfmap.memory",    # what is remembered, where and how it is folded
    "selfmap.harness",   # the programme around the core: runner, fences, supervisor, updates
    "selfmap.hands",     # hands, the computer body and the voice
    "selfmap.change",    # how the agent changes itself and its code
    "selfmap.checks",    # tests, configuration, levers and logs
)


def enabled() -> bool:
    return str(os.environ.get(LEVER, "on") or "on").strip().lower() not in {"0", "off", "false", "no"}


@frame_language.pinned
def body_map() -> str:
    """The whole map in the frame language of this turn; '' when this tree's catalog has no map."""
    try:
        parts = [frame_language.text("selfmap.head")]
    except KeyError:
        log.warning("карта тела: в каталоге кадра нет записи selfmap.head (%s) — библиотека без карты",
                   frame_language.language())
        return ""
    for key in SECTIONS:
        try:
            section = frame_language.text(key)
        except KeyError:
            log.warning("карта тела: в каталоге кадра нет раздела %s:%s — раздел пропущен",
                       frame_language.language(), key)
            continue
        if section:
            parts.append(section)
    return "\n\n".join(parts)


@frame_language.pinned
def catalog(skills_dir: Path) -> str:
    """The skill catalog from disk; '' when there is nothing on disk to catalogue."""
    skills_dir = Path(skills_dir)
    try:
        if not skills_dir.is_dir():
            return ""
    except OSError as exc:
        log.warning("каталог навыков не прочитался (%s) — в кадре без него", type(exc).__name__)
        return ""
    import skill_navigation
    try:
        return skill_navigation.owner_map(skills_dir / "INDEX.md")
    except Exception:
        log.warning("каталог навыков не собрался — в кадре без него", exc_info=True)
        return ""


@frame_language.pinned
def render(skills_dir: Path) -> str:
    """Map plus skill catalog for the persona; '' when the library is off or nothing can be produced."""
    if not enabled():
        return ""
    return "\n\n".join(part for part in (body_map(), catalog(skills_dir)) if part)
