"""Where this turn stands in a Telegram forum: the room, its topics, and what the other topics said last.

Until 3 December 2026 a turn that woke in a forum topic carried that topic's own tape and a line
about the transport. What the neighbouring topics were about reached the model only through its
hands, if it thought to look. Live Praxis orients every group turn with the room and its topics
(her orientation bundle and, since 2 December 2026, a preview of the neighbouring topics). The
owner's word of 3 December 2026: the agent's awareness of its place on Hélène is to be as close
to that as possible.

What this is: a bounded, read-only orientation built from the edition's own archives —
`memory/groups/<key>.jsonl` and the registry `memory/.state/group_context/<key>.json`.
What it is not: the current conversation (the turn's own history carries it), a command, a list
of who is present, or a claim about topics the archive has never seen.

Each neighbouring topic is named with its conversation key, and the header names the one hand
that reads a topic by that key (`read_other_chat`; there is no hand called `read_chat`). The
edition has no per-topic access list: the orientation brings the last message of the other
topics of the same forum in front of the model, and what may be said aloud stays the model's
decision under the owner's audience rules.

The owner can switch the orientation off (`PRAXIS_ROOM_ORIENTATION=off`, helene.json → env).
Adversarial review of 3 December 2026 hardened this module: a room is named by its title even
without a root registry row (the title of every topic carries it), a turn in the forum's own
root place gets its neighbours too, a malformed timestamp never outranks a real one, and a
registry or archive of an unexpected shape is named rather than trusted.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
from collections import Counter
from pathlib import Path

import frame_language

try:
    from .jsonl_tail import tail_lines
except ImportError:                       # the harness runs its modules as plain scripts too
    from jsonl_tail import tail_lines

log = logging.getLogger(__name__)

#: The owner's off switch for the orientation; the product default is on.
LEVER = "PRAXIS_ROOM_ORIENTATION"
PREVIEW_TOPICS = 5            # other topics named, the freshest first
PREVIEW_TEXT_CHARS = 300      # one last message per topic, after whitespace is collapsed
BUDGET_CHARS = 10_000         # the whole orientation stays below this
_TAIL_ROWS = 12               # rows read from the end of an archive to find its last live message
_KEY = re.compile(r"^(-?\d+)(?:__topic__(\d+))?$")
_OLDEST = (0.0, "")


class Topic:
    """One place of a forum: its conversation key, its name, and its last live message."""

    def __init__(self, key: str, thread: int | None, title: str, count: int | None):
        self.key = key
        self.thread = thread
        self.title = title                  # the topic's own name ('' when the intake never learned it)
        self.count = count                  # messages in the archive by the registry's count
        self.stamp = ""                     # the last message's own timestamp, as written
        self.order = _OLDEST                # (seconds, raw stamp): a real stamp always outranks a malformed one
        self.when = ""                      # the same moment as shown to the model
        self.who = ""
        self.text = ""
        self.mine = False
        self.error = ""
        self.receipt = None


def enabled() -> bool:
    return str(os.environ.get(LEVER, "on") or "on").strip().lower() not in {"0", "off", "false", "no"}


def _count(saved) -> int | None:
    value = saved.get("message_count") if isinstance(saved, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _stamp_order(stamp: str) -> tuple[float, str]:
    """Seconds since the epoch for a stamp the archive really wrote; the oldest slot for anything else."""
    try:
        moment = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return _OLDEST
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.timestamp(), stamp


def _split_titles(raw: dict[str, str], root_title: str) -> tuple[str, dict[str, str]]:
    """The room's name and each topic's own name.

    The intake stores a topic as '<room title> · <topic name>'. The room's name is taken from the
    root registry row when there is one; otherwise it is the part before the last separator that
    the topics share. A name the intake never learned is '' (the caller shows 'topic N').
    """
    room = root_title.split(" · ")[0].strip() if root_title else ""
    if not room:
        shared = Counter(title.rsplit(" · ", 1)[0].strip() for title in raw.values() if " · " in title)
        room = shared.most_common(1)[0][0] if shared else ""
    names = {}
    for key, title in raw.items():
        title = title.strip()
        if room and title.startswith(room + " · "):
            name = title[len(room) + 3:].strip()
        else:
            name = title.rsplit(" · ", 1)[1].strip() if " · " in title else title
        names[key] = "" if re.fullmatch(r"тема \d+", name) else name
    return room, names


def _topics(tree: Path, peer: str) -> tuple[list[Topic], str]:
    """The places of a forum known to the tree, and the raw title of its root row."""
    registry = tree / "memory" / ".state" / "group_context"
    rows: dict[str, Topic] = {}
    saved_rows: dict[str, object] = {}
    try:
        names = [path.name for path in registry.glob(f"{peer}*.json")]
    except OSError:
        return [], ""
    for name in names:
        match = _KEY.match(name[:-5])
        if not match or match.group(1) != peer:
            continue
        try:
            saved = json.loads((registry / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        saved_rows[name[:-5]] = saved
    # A topic archive that has no registry row yet still exists; its id is all that is known.
    try:
        for path in (tree / "memory" / "groups").glob(f"{peer}*.jsonl"):
            match = _KEY.match(path.stem)
            if match and match.group(1) == peer and path.stem not in saved_rows:
                saved_rows[path.stem] = {}
    except OSError:
        pass
    root_title = ""
    root = saved_rows.get(peer)
    if isinstance(root, dict) and not _KEY.match(peer).group(2):
        root_title = str(root.get("title") or "").strip()
    raw = {}
    for key, saved in saved_rows.items():
        thread = int(_KEY.match(key).group(2)) if _KEY.match(key).group(2) else None
        if thread is not None:
            raw[key] = str(saved.get("title") or "").strip() if isinstance(saved, dict) else ""
    room, names = _split_titles(raw, root_title)
    for key, saved in saved_rows.items():
        match = _KEY.match(key)
        thread = int(match.group(2)) if match.group(2) else None
        title = room if thread is None else names.get(key, "")
        rows[key] = Topic(key, thread, title, _count(saved))
    return [rows[key] for key in sorted(rows, key=lambda value: (rows[value].thread is not None,
                                                                rows[value].thread or 0))], root_title


def _last_message(tree: Path, topic: Topic, *, account='', owner_id='') -> None:
    """Fill in the last live message of a topic from the end of its archive."""
    archive = tree / "memory" / "groups" / f"{topic.key}.jsonl"
    if archive.is_symlink():
        topic.error = 'ValueError'
        return
    try:
        raw = tail_lines(archive, _TAIL_ROWS)
    except (OSError, ValueError, TypeError) as exc:
        topic.error = type(exc).__name__
        return
    for line in reversed(raw):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("system") or row.get("deleted"):
            continue
        if row.get('telegram_account', '') != account:
            continue
        if account:
            tag = row.get('source_audience') or {}
            if (not isinstance(tag, dict) or tag.get('chat') != topic.key
                    or tag.get('is_dm') is not False or tag.get('owner') is not False
                    or tag.get('owner_id') != owner_id or not row.get('source_message_id')):
                continue
        # Read the durable intent before exposing an old body from disk.
        # Do not mark an event consumed or skipped simply by looking at it.
        try:
            from deskd import freeze, telegram_revisions
            mid = str(row.get("source_message_id") or "")
            generation = freeze.generation(tree, topic.key, account)
            if freeze.blocked(tree, topic.key, account=account, generation=generation):
                return
            if mid:
                state = telegram_revisions.status(tree, account, topic.key, mid)
                if state and (state[1] or state[0] < 0 or state[0] != int(row.get("revision") or 0)):
                    continue
                topic.receipt = (topic.key, mid, state, generation)
        except Exception as exc:
            topic.error = type(exc).__name__
            return
        from group_context import _one_line
        text = _one_line(str(row.get("text") or "").replace("\x00", ""))
        if not text:
            continue
        stamp = str(row.get("timestamp") or "")
        topic.stamp, topic.order = stamp, _stamp_order(stamp)
        try:
            topic.when = dt.datetime.fromisoformat(stamp).astimezone().strftime("%d.%m %H:%M")
        except ValueError:
            topic.when = stamp[:16] or "?"
        topic.mine = bool(row.get("outgoing"))
        topic.who = str(row.get("sender_name") or "").strip() or "?"
        topic.text = text
        return


def _name(topic: Topic) -> str:
    if topic.thread is None:
        return frame_language.text('room.orientation.root')
    return topic.title or frame_language.text('room.orientation.untitled', id=str(topic.thread))


@frame_language.pinned
def bundle(tree, conversation, *, account='', owner_id='', previews=None, limit_topics: int = PREVIEW_TOPICS,
           text_chars: int = PREVIEW_TEXT_CHARS, budget: int = BUDGET_CHARS) -> str:
    """The orientation for a turn woken in `conversation`; '' when there is nothing to orient.

    A real Telegram key of a forum gets the orientation: a topic's turn sees the other topics,
    and a turn in the forum's own root place ('General') sees them too. A private chat, a window
    room and a group without topics return '': their turn has no neighbouring places.
    """
    if not enabled():
        return ''
    match = _KEY.match(str(conversation))
    if not match or not match.group(1).startswith("-"):
        return ''                       # not a group key: a private chat, a window room
    tree = Path(tree)
    peer, current_id = match.group(1), (int(match.group(2)) if match.group(2) else None)
    topics, root_title = _topics(tree, peer)
    current = next((topic for topic in topics if topic.thread == current_id), None)
    if current is None:
        if current_id is None:
            return ''                   # a group the tree knows no place of: nothing to orient
        current = Topic(str(conversation), current_id, "", None)
    others = [topic for topic in topics if topic is not current]
    if not others:
        return ''                       # a group without topics: no neighbouring places
    room = next((topic.title for topic in topics if topic.thread is None and topic.title), "")
    room = room or peer
    head = (frame_language.text('room.orientation.head', room=room, topics=len(topics),
                                current=_name(current), count=current.count)
            if current.count is not None else
            frame_language.text('room.orientation.head_no_count', room=room, topics=len(topics),
                                current=_name(current)))
    for topic in others:
        _last_message(tree, topic, account=account, owner_id=owner_id)
    live = sorted((topic for topic in others if topic.text), key=lambda topic: topic.order,
                  reverse=True)
    broken = [topic for topic in others if topic.error]
    parts = [head]
    if live:
        parts.append(frame_language.text('room.orientation.other'))
        shown, used = 0, 0                   # the budget measures the neighbour rows alone
        for topic in live:
            text = topic.text
            if len(text) > text_chars:
                from group_context import _cluster_cut
                text = text[:_cluster_cut(text, text_chars)].rstrip() + frame_language.text('room.orientation.cut')
            who = frame_language.text('room.orientation.me') if topic.mine else topic.who
            # `address`, not `key`: the catalog function's own first argument is called `key`.
            line = frame_language.text('room.orientation.row', topic=_name(topic), address=topic.key,
                                       when=topic.when, who=who, text=text)
            if shown >= max(1, int(limit_topics)) or used + len(line) > budget:
                break                 # rows travel whole; none fits — none is added
            parts.append(line)
            if previews is not None and topic.receipt is not None:
                previews.append(topic.receipt)
            shown += 1
            used += len(line)
        if shown < len(live):
            parts.append(frame_language.text('room.orientation.bounds', shown=shown, total=len(live)))
        else:
            parts.append(frame_language.text('room.orientation.all', total=len(live)))
    if broken:
        for topic in broken[:3]:
            parts.append(frame_language.text('room.orientation.unreadable', topic=_name(topic),
                                            reason=topic.error))
    if not live and not broken and others:
        parts.append(frame_language.text('room.orientation.none'))
    return "\n".join(parts)
