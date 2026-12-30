"""Pure source-to-dialogue renderer shared by ingress and derived cache proofs."""

import frame_language


def turns_to_dialogue(turns, *, exact: bool = False) -> tuple[list[dict], str]:
    """Лента с авторством -> (история ролями, то-на-что-она-отвечает-сейчас).

    Одно правило на личку и на группу: граница проходит по ЕЁ ПОСЛЕДНЕЙ реплике.
    Всё до неё включительно — разговор, всё после — то, что пришло и ждёт ответа.
    Если она здесь ещё не говорила либо последней говорила она сама — ролей нет и
    вызывающий идёт прежним путём: пустое user-сообщение хуже сплошного текста.
    """
    rows = [(bool(is_self), str(text)) for is_self, text in turns
            if exact or str(text).strip()]
    if not rows:
        return [], ""
    last_self = -1
    for i, (is_self, _text) in enumerate(rows):
        if is_self:
            last_self = i
    if last_self < 0:
        return [], ""
    history: list[dict] = []
    run_role, run_lines = "", []

    def flush() -> None:
        if run_lines:
            text = "\n\n".join(run_lines)
            history.append({"role": run_role, "content": text if exact else text.strip()})

    for is_self, text in rows[:last_self + 1]:
        role = "assistant" if is_self else "user"
        if role != run_role:
            flush()
            run_role, run_lines = role, []
        run_lines.append(text)
    flush()
    if not history:
        return [], ""
    current = "\n".join(text for _is_self, text in rows[last_self + 1:])
    if not current.strip():
        return [], ""
    return history, current


def fold_service_rows(rows) -> tuple:
    """Служебные строки ленты едут в кадр ВНУТРИ соседней реплики — не ходами и не в никуда.

    История в два шага. Сначала пометка обреза стояла нулевой строкой с живыми
    числами и рвала кэш-префикс комнаты (числа увезены в хвост, голова стала
    постоянной). Потом c82f38c8 чинил границу ролей — хвостовые числа фабриковали
    «реплику человека» после её ответа — и вырезал из ролевого пути ВСЕ службы
    разом. Цену замерила адверсарка 28.08: модель не видела ни «лента обрезана»,
    ни темы ветки — отвечала на срез как на целую ветку и не знала, в какой теме
    находится.

    Оба требования держатся одновременно: службы НЕ становятся ходами (граница
    ролей цела), но доезжают до модели. Головные — корень ветки, пометка обреза —
    приклеиваются ПЕРЕД первой репликой ленты; хвостовые — точные числа обреза —
    ПОСЛЕ последней, внутри её role_line. `line` не трогается: на нём стоят
    расписки и дифф продолжения разговора. Лента из одних служб отдаёт пустой
    кортеж — ходов не было и нет, прежняя граница дословно."""
    turns: list[tuple[bool, str, str]] = []
    pending_head: list[str] = []
    for row in rows:
        if bool(row.get("service")):
            text = str(row["role_line"])
            if turns:
                is_self, line, role_line = turns[-1]
                turns[-1] = (is_self, line, role_line + "\n" + text)
            else:
                pending_head.append(text)
            continue
        role_line = str(row["role_line"])
        if pending_head:
            role_line = "\n".join((*pending_head, role_line))
            pending_head.clear()
        turns.append((bool(row["self"]), str(row["line"]), role_line))
    return tuple(turns)


def is_archive_evidence(row):
    """The order of archive recovery says nothing about conversational order."""
    return bool(row.get('disputed') or row.get('archive_only') or row.get('deleted_later')
                or row.get('other_topic') or row.get('archive_maintenance_compact')
                or row.get('archive_residual'))


def active_rows(rows):
    return [row for row in rows if not is_archive_evidence(row)]


@frame_language.pinned
def presentation_rows(selection):
    """Resolve frozen file-epoch placeholders without editing the source tape.

    Use only receipts represented by visible rows. Neither out-of-scope
    residuals nor held occurrences are an extra source of messages.
    """
    rows = selection['rows']
    if not selection.get('residuals') and not selection.get('removed_mids'):
        return rows
    import group_context
    receipts = {(r['offset'], r['sha256']): r for r in selection.get('residuals', ()) if 'row' in r}
    removed = {str(mid) for mid in selection.get('removed_mids', ())}
    order = {eid: i for i, eid in enumerate(selection.get('life_order', ()))}
    represented = {(r.get('source') or {}).get('id') for r in rows if r.get('source')}
    promoted = {}
    result = []
    for row in rows:
        ref = row.get('archive_occurrence')
        receipt = receipts.get((ref['offset'], ref['sha256'])) if ref else None
        if receipt and row.get('archive_residual'):
            # A v4 tape or a waiting wake may predate the display-only
            # removal of life_source.line. Re-render from its own receipt.
            disputed = row.get('disputed') or row.get('archive_only') or receipt.get('archive_only')
            joined = selection.get('late_joins', {}).get(str(ref['offset']))
            deleted = row.get('deleted_later') or str(receipt['row']['message_id']) in removed
            if joined and not (disputed or deleted or row.get('other_topic')):
                eid = joined['source']['id']
                if eid in represented:
                    # Several topic aliases can attest the same event. Keep
                    # its other addresses without inventing duplicate turns.
                    line = frame_language.text('dialogue.same_event', offset=ref['offset'],
                                               sha256=ref['sha256'], event=eid)
                    row = dict(row, self=False, line=line, role_line=line)
                else:
                    represented.add(eid)
                    promoted[eid] = receipt['row']
                    row = joined
            else:
                if not row.get('archive_view') or deleted:
                    row = group_context.epoch_occurrence_row(
                        dict(receipt, archive_only=bool(disputed)),
                        deleted_later=deleted, elsewhere=row.get('other_topic'))
                if (ref == selection.get('archive_trigger') and not disputed
                        and not deleted and not row.get('other_topic')):
                    raw = receipt['row']
                    body = '\n'.join(filter(None, (raw.get('media'), raw.get('text'))))
                    line = f"#{raw['message_id']} {raw['sender_name']}: {body}"
                    row = dict(self=False, line=line, role_line=line)
        sid = str((row.get('source') or {}).get('source_id') or '')
        if sid.partition(':')[0] in removed and not sid.endswith(':delete'):
            line = row['line'] + '\n' + frame_language.text('helper.group_context.deleted_later')
            row = dict(row, self=False, deleted_later=True, line=line, role_line=line)
        result.append(row)
    if order and promoted:
        slots = [i for i, r in enumerate(result) if not is_archive_evidence(r)
                 and (r.get('source') or {}).get('id') in order]
        # Insert late confirmations into the established tape. Never sort
        # the established rows by Life time: an incoming reply can be stamped
        # at the whole second before the fractional time of the send itself.
        # A receipt already on the tape before a later exchange is an
        # upper bound on insertion. An explicit local reply has a lower
        # bound too: a reply cannot precede its confirmed parent.
        from bisect import bisect_left
        ranks, anchors, insertions = [], {}, {}
        for i in slots:
            source = result[i]['source']
            eid = source['id']
            if eid in promoted:
                raw = promoted[eid]
                at = bisect_left(ranks, order[eid])
                reply_to = raw.get('reply_to_message_id')
                if reply_to and raw.get('reply_scope') != 'peer_override':
                    at = max(at, anchors.get(str(reply_to), 0))
                insertions.setdefault(at, []).append(result[i])
                anchors[str(raw['message_id'])] = at
            else:
                ranks.append(max(ranks[-1], order[eid]) if ranks else order[eid])
                anchors[str(source.get('source_id')).partition(':')[0]] = len(ranks)
        merged = []
        n = 0
        for i in slots:
            eid = result[i]['source']['id']
            if eid in promoted:
                continue
            merged.extend(insertions.get(n, ()))
            merged.append(result[i])
            n += 1
        merged.extend(insertions.get(n, ()))
        for i, row in zip(slots, merged, strict=True):
            result[i] = row
    return result


def bind_trigger(selection, mid, sender_id, source_id):
    """Recover a real inbound wake even if its Life append failed.

    An unconfirmed historical edit is never an address. Numeric ordering,
    text similarity and the position in the residual suffix prove nothing.
    """
    if not selection.get('residuals') or mid is None or sender_id is None:
        return selection
    # A non-joining original can have the same author and numeric ID as
    # today's Life record, but different bytes. It cannot displace that record.
    for row in selection['rows']:
        sid = str((row.get('source') or {}).get('source_id') or '')
        if sid.partition(':')[0] == str(mid) and (sid == source_id or sid.endswith(':delete')
                                                   or source_id == str(mid)):
            return selection
    import group_context
    candidates = []
    for receipt in selection['residuals']:
        raw = receipt.get('row') or {}
        if raw.get('message_id') == mid and raw.get('kind') == 'deletion':
            return selection
        if (raw.get('message_id') != mid or raw.get('sender_id') != sender_id
                or raw.get('origin') != 'live' or raw.get('kind') != 'message'
                or raw.get('outgoing') or receipt.get('archive_only')):
            continue
        signature = group_context.epoch_life_signature(raw)
        if ((signature and signature[:2] == (source_id, 'in')) or
                (not signature and not raw.get('edited_at') and source_id == str(mid))):
            candidates.append({k: receipt[k] for k in ('offset', 'sha256')})
    if len(candidates) == 1:
        return dict(selection, archive_trigger=candidates[0])
    return selection


def epoch_rows(rows):
    """Coalesce only complete producer-stamped Telegram sends, as at ingress."""
    from logical_send import batch_groups
    rows = active_rows(rows)
    out = []
    for indexes in batch_groups([row.get("logical_send") if row["self"] else None
                                 for row in rows]):
        first = rows[indexes[0]]
        if len(indexes) == 1:
            out.append(first)
        else:
            body = "".join(rows[i]["role_line"] for i in indexes)
            out.append(dict(first, line="Praxis: " + body, role_line=body))
    return out


def epoch_dialogue(rows):
    turns = fold_service_rows(epoch_rows(rows))
    return turns_to_dialogue([(own, text) for own, _line, text in turns], exact=True)


@frame_language.pinned
def archive_text(rows):
    lines = []
    for row in rows:
        if not is_archive_evidence(row):
            continue
        source = row.get('source')
        prefix = (frame_language.text('dialogue.other_topic', chat=source['chat'],
                                      source_id=source['source_id']) + ' '
                  if source and row.get('other_topic') and source.get('chat') else '')
        lines.append(prefix + row['line'])
    return '\n'.join(lines)


@frame_language.pinned
def epoch_snapshot(selection):
    """Complete receipt (evidence first), plus only the actual dialogue turns."""
    rows = presentation_rows(selection)
    logical = epoch_rows(rows)
    flat = '\n'.join(row['line'] for row in logical)
    archive = archive_text(rows)
    return (archive + ('\n' if archive and flat else '') + flat, fold_service_rows(logical))
