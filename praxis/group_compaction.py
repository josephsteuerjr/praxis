"""An author's guide on the current Telegram tape, not another compact store.

The wake carries the native address → event election from the same life read
as the tape. The guide never searches message text, changes the evidence, or
claims that the range is still current when she asks to prepare it.
"""
from __future__ import annotations

import dialogue_projection as dialogue
from logical_send import batch_groups

BEGIN = "· начало свёртки ·"
END = "· конец свёртки ·"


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


def diagnostic(proposal: dict, *, marked=False, shown=None, reply_hand=True) -> str:
    if not proposal:
        return ""
    p = proposal
    title = ("КРИТИЧЕСКИЙ ПОРОГ. Настоятельно рекомендуется свернуть сейчас"
             if p['hard'] else "Рекомендуется свёртка")
    if marked:
        guide = ("Начало и конец свёртки отмечены в ленте. В неё входят только номера с ▸. "
                 "Номера твоих ответов стоят перед ними.")
        if shown is not None and shown < p['count']:
            guide += f" В этом кадре отмечено лишь {shown} из {p['count']}; сверь снимок."
    else:
        guide = "В этой версии ленты границы не отмечены. Проверь весь отрезок в снимке."
    when = ('Сначала реши, отвечать ли в чат. После reply или решения промолчать, не вызывая '
            'end_turn, перечитай отрезок отдельно через' if reply_hand else
            'Здесь ответ текстом завершает ход. Для свёртки до завершения перечитай отрезок через')
    return (
        f"──── ПАМЯТЬ КОМНАТЫ · {title}\n"
        f"Несвёрнутых сообщений Telegram с подтверждёнными номерами в этом месте: {p['total']}. "
        f"Порог рекомендации: {p['soft_at']}, критический: {p['hard_at']}. "
        f"Цель: оставить {p['remaining']}. Предлагаю свернуть {p['count']} "
        f"от #{p['from_id']} до #{p['to_id']} включительно. {guide}\n"
        f"{when} compact_prepare(from_id={p['from_id']}, to_id={p['to_id']}). "
        "Можешь сдвинуть границы, чтобы не оборвать эпизод.\n"
        "Через compact_write(snapshot, text) напиши для себя единое воспоминание, включая "
        "предыдущую свёртку, если она есть. Ориентир: 3–5 тысяч знаков. Восстанови, кто что "
        "сказал, как менялись смысл и настроение, что ты сама почувствовала и что осталось "
        "открытым. Сохрани характерные реплики. Не отправляй свёртку в чат."
    )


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
    turns = []
    for pos, (own, ids, texts) in enumerate(segments):
        numbers = ' '.join('—' if mid is None else ('▸' if selected(mid) else '') + f'#{mid}'
                           for mid in ids) if any(ids) else ''
        before = BEGIN + '\n' if pos == first else ''
        after = '\n' + END if pos == last else ''
        if own:
            if numbers:
                turns.append((False, f'{before}[далее твои сообщения: {numbers}]'))
            turns.extend((True, text) for text in texts)
            if after:
                turns.append((False, END))
        else:
            turns.append((False, before + (numbers + ' ' if numbers else '') + texts[0] + after))
    return turns, diagnostic(p, marked=bool(marked), shown=len(marked), reply_hand=reply_hand)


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
    text = user_msg if isinstance(user_msg, str) else (
        user_msg[0].get('text') if user_msg and user_msg[0].get('type') == 'text' else None)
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
