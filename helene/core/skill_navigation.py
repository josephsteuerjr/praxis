"""Edition skill locator: the disk owns existence, the authored INDEX owns purpose.

This adapter does not install or interpret a skill. The existing capabilities
parser owns normal navigation; this seam refuses to call a lossy decoder a clean
INDEX read in the Hélène model frame.

Until 3 December 2026 no automatic map went to non-owner turns. By the owner's word
of that day the map is part of the agent's awareness of itself and stands in the
persona of every turn (`self_map.render`), as the working library of live Praxis
does. The historical name `owner_map` is kept for its callers; the audience is no
longer decided here. The owner's off switch for that library is
`PRAXIS_SELF_LIBRARY=off`; while it is off the callers that still show a map decide
the audience themselves, as before.

A linked INDEX.md is never read through (adversarial review of 3 December 2026): a
link would let an external table replace every authored purpose. The files on disk
are still listed, each without a purpose, and the link is named to the model.
"""
from __future__ import annotations

from pathlib import Path

import capabilities
import frame_language


@frame_language.pinned
def owner_map(index_path: Path) -> str:
    index = Path(index_path)
    try:
        probe = getattr(index, "is_symlink", None)
        linked = bool(probe()) if callable(probe) else False
    except OSError as exc:
        return frame_language.text('skills.index_unreadable', error_type=type(exc).__name__)
    if linked:
        # A name inside the skills folder that is never a real file: the lister reads
        # descriptions from it, finds nothing, and names the skills from disk alone.
        return (frame_language.text('skills.index_symlinked') + "\n"
                + "\n".join(capabilities.navigation_rows(
                    index.parent / ".index-linked-not-read.md",
                    unread=frame_language.text('skills.purpose_not_read'))))
    if index.exists():
        try:
            before = index.read_bytes()
            before.decode("utf-8")  # the parser's errors='ignore' must not hide corruption
        except (OSError, UnicodeError) as exc:
            return frame_language.text('skills.index_unreadable', error_type=type(exc).__name__)
        result = capabilities.skill_navigation(index)
        try:
            if index.read_bytes() != before:
                return frame_language.text('skills.index_changed')
        except OSError:
            return frame_language.text('skills.index_unavailable')
        return result
    return capabilities.skill_navigation(index)
