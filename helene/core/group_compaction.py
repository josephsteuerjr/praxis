"""An author's guide on the current Telegram tape, not another compact store.

The wake carries the native address → event election from the same life read
as the tape. The guide never searches message text, changes the evidence, or
claims that the range is still current when she asks to prepare it.
"""
from __future__ import annotations

import dialogue_projection as dialogue
import frame_language
from logical_send import batch_groups


def plan(rows) -> dict:
    """Numeric inclusive bounds over eligible *messages*, not roles or ID span."""
    import memory_life as life
    total = len(rows)
    if total < life.GROUP_HOT_HI:
        return {}
    count = total - life.GROUP_HOT_LO
    ids = sorted(map(int, rows))
    return dict(from_id=ids[0], to_id=ids[count - 1], count=count, total=total,
                remaining=total - count, soft_at=life.GROUP_HOT_HI,
                hard_at=life.GROUP_HOT_HARD_HI, hard=total >= life.GROUP_HOT_HARD_HI)


@frame_language.pinned
def diagnostic(proposal: dict, *, marked=False, shown=None, reply_hand=True) -> str:
    if not proposal:
        return ""
    p = proposal
    text = frame_language.text
    title = text("group_guide.hard" if p["hard"] else "group_guide.soft")
    bounds = dict(from_id=p["from_id"], to_id=p["to_id"])
    recommendation = text("group_guide.range", **bounds, count=p["count"], total=p["total"],
                          remaining=p["remaining"], soft_at=p["soft_at"], hard_at=p["hard_at"])
    guide = text("group_guide.marked" if marked else "group_guide.unmarked")
    if marked and shown is not None and shown < p["count"]:
        guide += " " + text("group_guide.partial", shown=shown, count=p["count"])
    when = text("group_guide.reply" if reply_hand else "group_guide.terminal", **bounds)
    return "\n".join((title, recommendation + " " + guide, when, text("group_guide.write")))


def _segments(rows, logical, by_event, roles):
    """Retain every chunk address when ingress coalesces a logical send.

    A run of adjacent assistant messages is rendered as ONE assistant body
    (possibly the text of a simulated reply tool call). Give it one legend
    outside the body. No rendered metadata can become her words.
    """
    batches = batch_groups([r.get('logical_send') if r['self'] else None for r in rows])
    segments = []
    for row, batch in zip(logical, batches, strict=True):
        ids = []
        for index in batch:
            source = rows[index].get('source') or {}
            mid = by_event.get(source.get('id'))
            if source.get('unprovable') or source.get('state_residual'):
                mid = None
            ids.append(mid)
        own = roles and row['self']
        if not own or not segments or not segments[-1][0]:
            segments.append((own, [], []))
        segments[-1][1].extend(ids)
        segments[-1][2].append(row['role_line'] if roles else row['line'])
    return segments


def _annotate(segments, p, reply_hand):
    # Late edits may be appended far from their original neighbours and the
    # tape retains evidence outside the election. Bracket the visible extent;
    # ▸ on each selected ID distinguishes holes and mixed assistant batches.
    def selected(mid):
        return bool(p) and mid is not None and p['from_id'] <= mid <= p['to_id']

    marked = {mid: pos for pos, (_, ids, _) in enumerate(segments) for mid in ids if selected(mid)}
    first = min(marked.values(), default=None)
    last = max(marked.values(), default=None)
    begin = frame_language.text("group_guide.begin")
    end = frame_language.text("group_guide.end")
    turns = []
    for pos, (own, ids, texts) in enumerate(segments):
        numbers = ' '.join('—' if mid is None else ('▸' if selected(mid) else '') + f'#{mid}'
                           for mid in ids) if any(ids) else ''
        before = begin + '\n' if pos == first else ''
        after = '\n' + end if pos == last else ''
        if own:
            if numbers:
                legend = frame_language.text("group_guide.own", numbers=numbers)
                turns.append((False, before + legend))
            turns.extend((True, text) for text in texts)
            if after:
                turns.append((False, end))
        else:
            turns.append((False, before + (numbers + ' ' if numbers else '') + texts[0] + after))
    return turns, diagnostic(p, marked=bool(marked), shown=len(marked), reply_hand=reply_hand)


@frame_language.pinned
def project(selection, history, user_msg, *, reply_hand=True):
    """Return display-only history, current input and a separate bottom notice.

    Match the runner's exact role or flat rendering before marking it. The
    first text block can carry appended media notes; leave that suffix and
    every image untouched. An unmatched projection keeps all original bytes.
    """
    ids = (selection or {}).get('compact_ids')
    if not ids:
        return history, user_msg, ''
    p = plan(ids)
    rows = dialogue.active_rows(dialogue.presentation_rows(selection))
    logical = dialogue.epoch_rows(rows)
    if history:
        expected_history, expected = dialogue.epoch_dialogue(rows)
    else:
        expected_history, expected = [], '\n'.join(row['line'] for row in logical)
    text = user_msg
    if isinstance(user_msg, list) and user_msg and isinstance(user_msg[0], dict):
        if user_msg[0].get('type') == 'text':
            text = user_msg[0].get('text')
    if (history != expected_history or not expected or not isinstance(text, str)
            or not (text == expected or text.startswith(expected + '\n\n'))
            or history and any(row.get('service') for row in logical)):
        return history, user_msg, diagnostic(p, reply_hand=reply_hand)
    by_event = {event: int(mid) for mid, event in ids.items()}
    segments = _segments(rows, logical, by_event, bool(history))
    turns, notice = _annotate(segments, p, reply_hand)
    if history:
        history, current = dialogue.turns_to_dialogue(turns, exact=True)
    else:
        current = '\n'.join(line for _, line in turns)
    current += text[len(expected):]
    if isinstance(user_msg, list):
        current = [dict(user_msg[0], text=current), *user_msg[1:]]
    return history, current, notice
