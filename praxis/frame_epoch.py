"""Frozen group epoch E and source-complete append tape, selected per wake.

PRAXIS_FRAME_EPOCH and PRAXIS_FRAME_EPOCH_ROOMS select the existing rollout
(default off; '*' all groups, never DMs). ARCHITECTURE.md owns the source
contract: canonical current uncovered life + exact residuals, not a numeric
anchor or a replay of the entire historical raw archive. Producer-stamped live
archive receipts preserve failed life writes; backfill is archival evidence.

E, summary, tape, source boundary and cursor travel together in GroupWake.
The existing epoch JSON is the sole durable store, with one writer lock for
prepare/serve/flip. Selected text is never silently shortened or replaced by a
sliding window. Oversized/incomplete sources remain on disk with an explicit
operational outcome; no model is called by this module and no compactor added.

On a proven forum the life read of a place carries the hot rows of every key
folded into it, neighbouring topics included. A topic tape selects only the rows
of its own place; the rows left out stay in the canon, are counted in the
selection (`hot_scope`) and never printed. Whole-room selections do not change.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import json
import logging
import os
import re
import sys
import time
import threading
import uuid
from pathlib import Path

log = logging.getLogger("praxis-epoch")

BASE = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
STORE = BASE / "memory" / ".state" / "epoch"
SCHEMA = 1
LEVER = "PRAXIS_FRAME_EPOCH"
ROOMS = "PRAXIS_FRAME_EPOCH_ROOMS"
# Existing source-capacity setting (0 = unlimited). Preserve full material and
# raise EpochUnavailable on overflow, never substitute the old sliding window.
MAX_CHARS_ENV = "PRAXIS_FRAME_EPOCH_MAX_CHARS"
DEFAULT_MAX_CHARS = 400_000

_ON = {"1", "true", "yes", "on"}

# Заголовки ярусов конверта, которые едут в E. Сверка по ЗАГОЛОВКУ ярлыка (до скобочной
# оговорки сборщика, `frame_layout.split_title`), префиксом — как в `frame_layout._TIERS`.
# Живые ярусы с тем же корнем названы отдельно и проверяются ПЕРВЫМИ.
STABLE_PREFIXES = (
    "Canonical desire continuity",
    "Ранее в этом диалоге",
    "Мои досье на людей",
    "Карта памяти",
    "Почтовый ящик — ЛОКАТОР",
    "Куда здесь уходит ответ",
    "Эта комната",
)
# ⚑ ЕЁ §5.1, дословно (личка 15.09 11:26): «„Визитка“ и „Mutable operational continuity“ — в
# хвост, не разрез внутри E». Первая редакция кандидата держала визитку в E, а её живую
# фактуру (расход, окна, карточки) выносила отдельным ярусом — это и есть разрез, который
# она отклонила. Визитка целиком остаётся живым ярусом конверта; в E её нет.
LIVE_PREFIXES = (
    "Эпоха этой комнаты",
)
# Ярусы, которые под эпохой рождаются здесь. Ярлыки — литералы кадра: причины и слоты в
# `frame_layout._TIERS` по префиксу.
LIVE_TIER = ("Эпоха этой комнаты — живая справка (что заморожено, что изменилось после; "
             "в эпоху не входит)")

_BOUND: contextvars.ContextVar = contextvars.ContextVar("praxis_epoch_anchor", default=None)
_TAKEN: contextvars.ContextVar = contextvars.ContextVar("praxis_epoch_message", default=None)
_ACTIVE: contextvars.ContextVar = contextvars.ContextVar("praxis_epoch_active", default=False)
_TAPE: contextvars.ContextVar = contextvars.ContextVar("praxis_epoch_tape", default=None)
_STORE_LOCK = threading.RLock()


@contextlib.contextmanager
def tape_store_guard(chat_id):
    """All writers of the existing epoch JSON share this transaction."""
    from self_model import FileLock
    with _STORE_LOCK, FileLock(path_for(chat_id).with_suffix(".lock"),
                               timeout=30.0, stale_after=300.0, heartbeat=5.0):
        yield


class EpochUnavailable(RuntimeError):
    """Full source is retained, but cannot honestly be served as an ordinary pass."""

    def __init__(self, message, *, selection=None):
        super().__init__(message)
        self.selection = selection


def require_servable(selection):
    capacity = selection["capacity"]
    if not selection["complete"] or not capacity["within"]:
        raise EpochUnavailable(
            f"epoch_source_unavailable: chat={selection['chat']} n={selection['n']} "
            f"chars={capacity['chars']} cap={capacity['cap']} gaps={len(selection['gaps'])}; "
            "full tape retained in epoch JSON; no sliding fallback. "
            "Inspect residual sources/coverage or explicitly revise the source capacity setting.",
            selection={key: copy.deepcopy(selection.get(key)) for key in
                       ("chat", "scope", "capacity", "complete", "n", "summary_policy")})


def _dialogue_order(rows, peer_id):
    """Telegram supergroups share one sequence of message numbers. Incoming
    timestamps have second precision, local send receipts fractional seconds.
    Break ties only among original messages of this peer within one second.
    Never reorder journal records, edits, placeholders or the frozen prefix.
    """
    if not str(peer_id).startswith('-100'):
        return rows
    from itertools import groupby
    from memory_life import _epoch

    def second(row):
        mid = str(row.get('source_id') or '')
        if (row.get('source') == 'telegram' and not row.get('state_residual')
                and str(row.get('chat')).partition('__topic__')[0] == str(peer_id)
                and mid.isascii() and mid.isdecimal() and len(mid) <= 19 and int(mid) > 0):
            ts = _epoch(row.get('ts'))
            if 0 < ts < float('inf'):
                return int(ts)

    result = []
    for key, group in groupby(rows, second):
        batch = list(group)
        if key is not None and len(batch) > 1:
            batch.sort(key=lambda row: int(row['source_id']))
        result.extend(batch)
    return result


def _hot_key(row):
    return hashlib.sha256(json.dumps(
        [row.get("id"), row.get("source_id"), row.get("direction"), row.get("line")],
        ensure_ascii=False).encode()).hexdigest()


def _hot_key_of_rendered(rendered):
    """`_hot_key` of the life row a tape row was rendered from (`_hot_row`)."""
    if rendered.get('disputed_hot_key'):
        return rendered['disputed_hot_key']
    source = rendered.get("source") or {}
    return _hot_key(dict(id=source.get("id"), source_id=source.get("source_id"),
                         direction="out" if rendered.get("self") or rendered.get("other_topic") else "in",
                         line=rendered.get("line")))


def _hot_row(row):
    line, actor = row["line"], row.get("actor") or ""
    own = row["direction"] == "out"
    prefix = actor + ": "
    return {"self": own, "line": line,
            "role_line": line[len(prefix):] if own and actor and line.startswith(prefix) else line,
            "logical_send": copy.deepcopy((row.get("meta") or {}).get("logical_send")),
            "source": {key: row.get(key) for key in
                       ("id", "source_id", "chat", "unprovable", "state_residual")}}


# Hot rows follow the scope of the wake on a proven forum. The policy name travels
# in every selection (`hot_scope`), so a narrowed tape is observable, never silent.
HOT_SCOPE = "place_v1"


def _hot_message_id(row):
    """Leading Telegram message id of a life row: `12`, `12:edit:<revision>`, `12:delete`."""
    head = str(row.get("source_id") or "").split(":", 1)[0]
    return int(head) if head.isdigit() else None


def hot_scope_proven(peer_id, topic_id) -> bool:
    """Does the route registry prove a forum for the place of this wake?

    Only Telegram's direct `true` splits a room into places
    (`telegram_routes.read_scope`); `false`, `unknown` and an unreadable registry
    all mean one conversation, and then no hot row is filtered. The caller's
    `whole_room=False` alone is not enough: a narrow scope asked for an unproven
    room must not cost her the room's own hot rows.
    """
    import telegram_routes  # noqa: PLC0415 — только чтение реестра, без цикла импорта
    try:
        return telegram_routes.status_at(peer_id, topic_id)[0] == telegram_routes.TRUE
    except Exception:
        log.debug("реестр маршрутов не ответил [%s]", peer_id, exc_info=True)
        return False


def _same_topic(topic, wanted) -> bool:
    """None equals None (General); a number equals its string form from a stored scope."""
    if topic == wanted:
        return True
    return topic is not None and wanted is not None and str(topic) == str(wanted)


def _hot_place(row, *, chat_id, peer_id, topic_id, members) -> str:
    """Where a hot life row was said, read from its OWN key. -> "in" | "out" | "unknown"

    The life read covers every key folded into the place, so a forum snapshot holds
    the hot rows of neighbouring topics too. A row proves its place only by the key
    it was written under (`chat`), by the same rule the archive occurrences of this
    tape already follow: the key of the wake, its topic, an explicitly allowed
    member, or the root message of the wake's thread. Root/General and our own
    pseudo-branches are not told apart by a guess here: `members` comes from the
    route registry (`read_scope`) and names them.

    "unknown" — no readable key, a key of another room or a malformed one — is
    kept and counted, never dropped: an unprovable place must not cost her a
    line of the current conversation. Everything else is another place of the
    same room ("out"): its rows stay in the canon and are only not displayed.
    """
    import telegram_routes  # noqa: PLC0415 — только строковые функции, без чтения реестра
    chat = row.get("chat")
    if chat is None and isinstance(row.get("source"), dict):
        chat = row["source"].get("chat")
    chat = str(chat or "")
    if not chat:
        return "unknown"
    if chat == str(chat_id):
        return "in"
    room = telegram_routes.room_of(chat)
    if room != str(peer_id):
        return "unknown"
    topic = telegram_routes.topic_of(chat)
    if (topic is None and room != chat) or (topic is not None and topic <= 0):
        return "unknown"
    if (_same_topic(topic, topic_id)
            or members is not None and any(_same_topic(topic, item) for item in members)):
        return "in"
    if topic_id is not None and _same_topic(_hot_message_id(row), topic_id):
        return "in"
    return "out"


ARCHIVE_GRACE_ENV = "PRAXIS_EPOCH_ARCHIVE_GRACE_SEC"
DEFAULT_ARCHIVE_GRACE_SEC = 120.0


def archive_grace_sec() -> float:
    try:
        return max(0.0, float(os.getenv(ARCHIVE_GRACE_ENV, str(DEFAULT_ARCHIVE_GRACE_SEC)) or 0))
    except ValueError:
        return DEFAULT_ARCHIVE_GRACE_SEC


def _occurrence_age(row: dict, now: float) -> float | None:
    """Seconds since the Telegram event an archive row records (deletion, edit or send)."""
    import datetime
    stamp = row.get("deleted_at") if row.get("kind") == "deletion" else (
        row.get("edited_at") or row.get("timestamp"))
    try:
        at = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=datetime.timezone.utc)
    return now - at.timestamp()


# Only the large receipt array can be reused. Every prepare reads the durable
# bytes, proves their full hash and still joins *each* receipt to today's life
# events, scope and deletion lineage. No selection, authority or grace is cached.
# One bounded slot under tape_store_guard. Public load() always returns fresh JSON.
_RECEIPT_CACHE = None
_RECEIPT_LIMIT = 48 * 1024 * 1024


def _read_for_prepare(chat_id):
    global _RECEIPT_CACHE
    try:
        path = path_for(chat_id)
    except OSError:
        # The namespace itself may be unreadable. A cache miss is safe;
        # never substitute a legacy path for an inaccessible active one.
        _RECEIPT_CACHE = None
        return {}, None
    hit = _RECEIPT_CACHE
    if hit is None or hit[0] != path:
        return load(chat_id) or {}, None
    try:
        raw = path.read_bytes()
    except OSError:
        _RECEIPT_CACHE = None
        return load(chat_id) or {}, None
    if hashlib.sha256(raw).digest() != hit[1]:
        _RECEIPT_CACHE = None
        return load(chat_id) or {}, None
    record = json.loads(hit[2])
    # prepare only appends to this list. Item dictionaries are private, read-only
    # inputs. They never escape to a wake (the return value is deep-copied).
    record["tape"]["residuals"] = list(hit[3])
    return record, hit


def _save_prepared(path, record, hit, *, reuse_unchanged=False):
    global _RECEIPT_CACHE
    tape = record["tape"]
    rows = tape["residuals"]
    if len(rows) < 1024:
        _write_atomic(path, json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        if _RECEIPT_CACHE is not None and _RECEIPT_CACHE[0] == path:
            _RECEIPT_CACHE = None
        return

    def encode(data):
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    # A boundary change may replace or drop receipts. Only an unchanged array
    # prefix by object identity can be copied verbatim from the previous write.
    prefix = ()
    body = b""
    if (hit is not None and len(rows) >= len(hit[3])
            and all(a is b for a, b in zip(rows, hit[3]))):
        prefix, body = hit[3], hit[4]
    tail = encode(rows[len(prefix):])
    if len(tail) > 2:
        body = body + (b"," if body else b"") + tail[1:-1]
    # Replace exactly one self-generated JSON string, never a user field.
    # Under the same epoch lock, an already verified receipt array plus an
    # identical envelope is the exact file on disk. Don't join/copy the body
    # or republish it on a repeated read by the offline owner.
    compare = reuse_unchanged and hit is not None and len(rows) == len(prefix)
    marker = hit[5] if compare else uuid.uuid4().hex
    header = encode(dict(record, tape=dict(tape, residuals=marker)))
    if compare and header == hit[2]:
        return
    token = encode(marker)
    if header.count(token) != 1:
        _write_atomic(path, encode(record))
        _RECEIPT_CACHE = None
        return
    before, after = header.split(token)
    payload = b"".join((before, b"[", body, b"]", after))
    next_hit = None
    if len(payload) <= _RECEIPT_LIMIT and len(rows) <= 50000:
        # Finish even optional work BEFORE publishing the new cursor.
        try:
            next_hit = (path, hashlib.sha256(payload).digest(), header,
                        prefix + tuple(json.loads(tail)), body, marker)
        except (ValueError, RecursionError, MemoryError):
            pass
    _write_atomic(path, payload)
    _RECEIPT_CACHE = next_hit


def _save_envelope(path, record, hit):
    """Update an envelope under the same lock without rewriting JSON in pretty form."""
    if isinstance((record.get("tape") or {}).get("residuals"), list):
        _save_prepared(path, record, hit)
    else:
        _write_atomic(path, json.dumps(record, ensure_ascii=False, indent=1))


def _disputed_events(db, peer):
    """Only the small pinned set. This does not import any other topic's text."""
    import forks_archive
    return {eid: mid for mid, eid in db.execute('''
        SELECT DISTINCT a.mid,e.id FROM archive_receipt a INDEXED BY archive_disputed
        CROSS JOIN ev e INDEXED BY ev_winner ON e.peer=a.peer AND e.mid=a.mid
        WHERE a.peer=? AND a.revision=4 AND e.current=1 AND e.mid IS NOT NULL''', (str(peer),))
        if forks_archive.disputed(db, peer, mid)}


def _disputed_folds(db, peer, *, held=None):
    """Follow only presentable parents; historical coverage itself never changes."""
    if held is None:
        held = _disputed_events(db, peer)
    result = {}
    for eid, mid in held.items():
        for cid, in db.execute('''WITH RECURSIVE up(kind,id) AS (
                VALUES ('event',?) UNION
                SELECT 'fold',e.parent FROM up CROSS JOIN fold_edge e INDEXED BY fold_reverse
                CROSS JOIN fold f ON f.id=e.parent
                WHERE e.kind=up.kind AND e.source=up.id AND f.presentable=1)
                SELECT id FROM up WHERE kind='fold' ''', (eid,)):
            result.setdefault(cid, set()).add(mid)
    return result


def _file_disputed_folds(presentable, held):
    """The file graph proves strictly increasing depth, even for rolling chains."""
    result = {}
    for cid in sorted(presentable, key=lambda key: presentable[key][0]['depth']):
        meta = presentable[cid][0]
        mids = {held[eid] for eid in meta['source_event_ids'] if eid in held}
        for child in meta['source_compact_ids']:
            mids.update(result.get(child, ()))
        if mids:
            result[cid] = mids
    return result


def _mark_summary_block(snapshot, meta, mids):
    import group_context
    import memory_life
    head = memory_life._summary_block(meta, '').rstrip()
    ids = ', '.join(f'#{m}' for m in sorted(mids))
    marked = (head.replace('CURRENT RECAP', 'RECAP') + (f' {ids}: ' if ids else ' ')
              + group_context.DISPUTED.rstrip())
    snapshot['summary'] = snapshot['summary'].replace('\n\n' + head, '\n\n' + marked)


def _mark_disputed_summary(db, peer, snapshot, held, wake):
    """Mark only headers the scoped summary selected. Do not reselect or edit recaps."""
    if not held or not snapshot['summary']:
        return
    import memory_life
    for cid, mids in _disputed_folds(db, peer, held=held).items():
        if f'\n\n[compact {cid} · ' not in snapshot['summary']:
            continue
        # Quoting another recap's header in the text of a selected one must
        # not reveal a native address from a different place or forum topic.
        body = db.execute('''SELECT b.display,o.place,o.origins FROM fold_origin o
            JOIN fold_body b ON b.id=o.id WHERE o.id=? AND o.visible=1''', (cid,)).fetchone()
        if not body:
            continue
        display, place, origins = body
        if place != snapshot.get('shared_room'):
            _, includes = memory_life._group_scope(wake)
            if place != snapshot['place'] or not all(includes(c, m) for c, m in json.loads(origins).items()):
                continue
        _mark_summary_block(snapshot, json.loads(display), mids)


def _file_presentation(snapshot, pins, presentable, *, wake, scope, scoped):
    """Revoke frozen speech on a *peer-wide* change, not just on the next fold.

    A local election can still show a superseded event when another topic owns
    the deletion or newer edit. Never import that other topic's winner here.
    """
    import archive_repair
    snapshot['boundary'] = archive_repair.digest([snapshot['boundary'], 'file-pins-v1', [
        [mid, sorted(state.sources), state.deleted, state.disputed, (state.winner or {}).get('id')]
        for mid, state in sorted(pins.items())]])
    affected = {eid: mid for mid, eid, _, _ in snapshot['telegram_rows'] if mid in pins}
    held = {eid: mid for eid, mid in affected.items() if pins[mid].disputed}
    if held and snapshot['summary']:
        # The summary may include a wider historical place. A warning on
        # its recap must not disclose a neighbour's native message number.
        def visible(mid):
            event = pins[mid].winner
            return event and (not scoped or _hot_place(
                dict(chat=event['chat_id'], source_id=event['source_id']), chat_id=wake,
                peer_id=scope['peer_id'], topic_id=scope['topic_id'], members=scope['members']) == 'in')

        for cid, mids in _file_disputed_folds(presentable, held).items():
            if f'\n\n[compact {cid} · ' in snapshot['summary']:
                _mark_summary_block(snapshot, presentable[cid][0], {mid for mid in mids if visible(mid)})
    hot = []
    for row in snapshot['hot']:
        mid = affected.get(row['id'])
        if mid is None and row.get('state_residual') and str(row.get('source')).casefold() == 'telegram':
            mid = _hot_message_id(row)
        state = pins.get(mid)
        if state:
            if state.disputed and row.get('state_residual'):
                # State-only rows need not have a unique (or any) event id.
                row = dict(row, _file_dispute=mid)
            elif not state.disputed and (row['id'] != state.winner['id'] or row.get('state_residual')):
                continue
        hot.append(row)
    snapshot['hot'] = hot
    return held


def prepare_tape(chat_id, *, peer_id, topic_id=None, whole_room=False,
                 members=None, thread_word=None, summary_max_chars=7000, for_wake=False):
    """Current canonical life baseline + append-only archive after bootstrap.

    Prebaseline archive is retained raw evidence, NOT assumed covered or selected.
    The cursor precedes the coherent life read, so neither ingestion write order
    loses a message between the two. Future orphan archive occurrences survive
    subsequent authored folds until exact source coverage can account for them.
    A surviving occurrence of a message whose current revision is a deletion is
    rendered as deleted evidence, never as her turn or as live speech.
    An exact superseded revision (its own life event is no longer current) retires
    once every current revision of its Telegram lineage is represented (hot or covered
    by a fold); the raw archive keeps its bytes. Absence or a numeric id proves nothing.
    A fresh unjoined live occurrence from others (younger than the grace) is held
    unrendered: its life write may still be in flight; her own sends render at once. A
    later selection joins it or, past the grace, renders it raw as before, so a failed
    life write is still recovered. Her own send from another topic of a whole-room
    selection is evidence, never her turn in this topic.

    The hot rows follow the scope of the wake (02.12.2026). A life read covers every
    key folded into the place, so on a forum it also carries the hot rows of
    neighbouring topics; they used to be emitted unfiltered and were the largest part
    of a large group turn. Where the route registry proves a forum and the selection
    is not whole-room, a hot row is selected only when its own key proves the current
    place (`_hot_place`). This is display only: the summary (root recaps included),
    the raw archive, canonical events, coverage and the fold graph are untouched, and
    `selected["hot_scope"]` counts the current hot layer on every pass — rows shown,
    rows shown unproven, rows and chars left out — never their text.
    Legacy v4 keeps frozen rows. With the SQL writer the durable ledger lives
    in archive_receipt instead: reselect today's current hot layer and pending
    in-scope receipts, never carry old speech or scope proofs across a cut.
    """
    import forks_runtime
    import group_context
    import memory_life

    def in_scope(raw):
        return (whole_room or raw.get("topic_id") == topic_id
                or members is not None and raw.get("topic_id") in members
                or topic_id is not None and topic_id in
                (raw.get("message_id"), raw.get("reply_to_message_id")))

    scope = dict(peer_id=str(peer_id), topic_id=topic_id, whole_room=bool(whole_room),
                 members=sorted(members, key=lambda item: (item is not None, item))
                 if members is not None else None,
                 thread_word=thread_word)
    with tape_store_guard(chat_id):
        store = forks_runtime.active()
        initial = None
        record, receipt_hit = _read_for_prepare(chat_id)
        old = record.get("tape") or {}
        joins = []
        joined_proofs = {}
        display_only = set()
        disputed_events = {}
        pins = {}
        scoped = not whole_room and hot_scope_proven(peer_id, topic_id)
        if store is None:
            import forks_service
            bootstrap = group_context.archive_cursor(peer_id)
            if old.get("v") != 4:
                initial = group_context.archive_occurrences(peer_id)
            batch = initial
            # Read file pins and the scoped snapshot under the same reentrant
            # room guard. Do not take the archive lock inside the Life guard.
            legacy = forks_service._mode(memory_life.MEM_DIR) == 'legacy'
            with (memory_life._state_write_guard(memory_life.place_key(chat_id))
                  if legacy else contextlib.nullcontext()):
                if legacy:
                    import forks_file_view
                    pins = forks_file_view.for_peer(peer_id)
                presentable = {}
                snapshot = memory_life.epoch_snapshot(
                    chat_id, summary_max_chars=summary_max_chars, tape_peer=peer_id, _joins=joins,
                    whole_topic=topic_id if whole_room else None,
                    **({'_presentable': presentable} if any(s.disputed for s in pins.values()) else {}))
            if pins:
                disputed_events = _file_presentation(snapshot, pins, presentable, wake=str(chat_id),
                                                      scope=scope, scoped=scoped)
        else:
            import forks_archive
            with forks_archive.cut_guard(store, peer_id):
                batch = forks_archive.batch(store, peer_id, topic_id, members, whole_room, in_scope=in_scope)
                bootstrap = batch['cursor']
                snapshot, joined = store.snapshot(
                    chat_id, peer_id=peer_id, topic_id=topic_id, whole_room=whole_room,
                    members=members, summary_max_chars=summary_max_chars,
                    occurrences=batch['occurrences'])
                disputed_events = _disputed_events(store.db, peer_id)
                _mark_disputed_summary(store.db, peer_id, snapshot, disputed_events, str(chat_id))
                # An in-scope receipt can display its exact current Life event
                # even if another place owns it. Keep the fold snapshot intact.
                compact_snapshot = snapshot
                local = {r['id'] for r in snapshot['hot']}
                extra = []
                for eid, (row, proof) in batch['display'].items():
                    if eid not in local:
                        display_only.add(eid)
                        extra.append(row)
                    elif not scoped or _hot_place(row, chat_id=chat_id, peer_id=peer_id,
                                                  topic_id=topic_id, members=members) != 'out':
                        continue
                    joined_proofs[_hot_key(row)] = proof
                if extra:
                    snapshot = dict(snapshot, hot=sorted(snapshot['hot'] + extra,
                                    key=lambda r: (memory_life._epoch(r['ts']), r['id'])))
                cut = forks_archive.store_cut(store, chat_id, peer_id)
            joins.append(joined)
        import archive_repair
        archive_compacts = (archive_repair.receipts(peer_id, _frame=True) if store is None else
                            archive_repair.selected_receipts(store, peer_id, batch['occurrences']))
        if archive_compacts:
            snapshot["boundary"] = archive_repair.digest([
                snapshot["boundary"], [[r["selection"], r["body_sha256"]] for r in archive_compacts]])
        summary_policy = dict(max_chars=summary_max_chars, sha256=hashlib.sha256(
            snapshot["summary"].encode("utf-8")).hexdigest())
        same = (old.get("v") == 4 and old.get("boundary") == snapshot["boundary"]
                and old.get("scope") == scope and old.get("flip_id") == record.get("pending_id")
                and old.get("summary_policy") == summary_policy)
        if same and store is not None:
            tape = dict(old, rows=[], seen_hot=[], residuals=[], gaps=[])
        elif same:
            # load() returned a fresh JSON tree, private to this locked transaction.
            # Only the returned selection needs detaching from the store.
            tape = old
        else:
            n = max(int(record.get("n") or 0), int(old.get("n") or 0)) + 1
            anchor = next((int(str(r.get("source_id") or "").split(":", 1)[0])
                           for r in snapshot["hot"]
                           if str(r.get("source_id") or "").split(":", 1)[0].isdigit()), 0)
            tape = dict(v=4, n=n, anchor=anchor, boundary=snapshot["boundary"],
                        scope=scope, flip_id=record.get("pending_id"), summary=snapshot["summary"],
                        summary_policy=summary_policy,
                        frozen_at=_stamp(), reason=("flip: " + str(record["pending"])
                                                   if record.get("pending") else "source_boundary"),
                        rows=[], cursor=old.get("cursor") if old.get("v") == 4 else bootstrap,
                        bootstrap_cursor=old.get("bootstrap_cursor", bootstrap),
                        selection="canonical_current_uncovered_plus_future_archive",
                        prebaseline_archive="retained_archival_evidence_not_claimed_covered",
                        seen_hot=[], residuals=[], gaps=[])
        covered = set(snapshot["covered_event_ids"])
        current_ids = set(snapshot.get("current_event_ids", [r["id"] for r in snapshot["hot"]]))
        if joins:
            events, revisions, lineage, deleted = joins[0]
        else:
            events, revisions = {}, {}
            lineage, deleted = {}, set()
            identities_for_peer = snapshot.get("telegram_rows")
            if identities_for_peer is None:  # Older snapshots with full event records.
                identities_for_peer = memory_life.epoch_telegram_rows(snapshot["events"], peer_id)
            for mid, eid, signature, is_delete in identities_for_peer:
                events.setdefault(signature, []).append(eid)
                if ":edit:" in signature[0] or signature[0].endswith(":delete"):
                    revisions.setdefault(signature[:2], []).append(eid)
                if eid in current_ids:
                    lineage.setdefault(mid, []).append(eid)
                    if is_delete:
                        deleted.add(mid)
        ordered = _dialogue_order(snapshot['hot'], peer_id)
        hot = {str(r["id"]): r for r in ordered if not r.get("state_residual")}
        seen = set(tape["seen_hot"])
        # Hot rows follow the wake's scope only where the room is a proven forum.
        verdicts = {}
        hot_keys = {}

        def hot_key(row):
            key = id(row)
            if key not in hot_keys:
                hot_keys[key] = _hot_key(row)
            return hot_keys[key]
        if store is None and old.get("scope") == scope:
            for rendered in old.get("rows", []):
                proof = rendered.get("scope_join")
                if proof:
                    joined_proofs[_hot_key_of_rendered(rendered)] = proof

        def verdict_of(row, identity):
            """One decision per hot row per pass, read from the row's own key only."""
            if identity not in verdicts:
                verdicts[identity] = _hot_place(row, chat_id=chat_id, peer_id=peer_id,
                                                topic_id=topic_id, members=members)
            return verdicts[identity]
        # Messages whose CURRENT Telegram revision is a deletion. Folds cover the current
        # revision only, so once a tombstone is folded its original bytes stay an uncovered
        # residual forever while the deletion row is retired. Such a row keeps its exact
        # bytes as evidence but is rendered as deleted, never as standing speech.
        # Current life revisions per Telegram message (peer-wide lineage). An archive
        # occurrence that joins exactly to a SUPERSEDED revision (an original later edited
        # or deleted) is never covered by itself: folds cover the current revision only, so
        # it used to stay a residual forever. AbstractDL 15.11.2026: 1948 such originals,
        # packed into 32 maintenance recaps, were ~345K of a ~385K epoch at its 400K cap.

        def emit(row, *, joined=False, proof=None):
            identity = hot_key(row)
            if identity in seen:
                return
            if scoped and not joined and verdict_of(row, identity) == "out":
                return  # another place of the room: kept in the canon, only not displayed
            rendered = _hot_row(row)
            if ((snapshot.get("shared_room") or row.get('id') in display_only) and rendered["self"]
                    and str(row.get("chat")) != str(chat_id)):
                # Other threads' sends are evidence, not a turn of this topic.
                rendered.update(self=False, other_topic=True, role_line=row["line"],
                                logical_send=None)
            if joined and proof is not None:
                rendered["scope_join"] = copy.deepcopy(proof)
            dispute = row.get('_file_dispute', disputed_events.get(row['id']))
            if dispute is not None:
                # The conflict concerns what stands, not the authenticity of
                # the recorded Life row. Equal-second edits need not be ordered.
                from forks_file_view import LIFE_NOTICE
                note = ('[Остаток буфера, подтверждение в Life не установлено. Есть неподтверждённая '
                        'архивная правка. Не считать действующей договорённостью.] '
                        if row.get('state_residual') else LIFE_NOTICE)
                line = f"[Life #{dispute}] " + note + row['line']
                rendered.update(disputed=True, self=False, logical_send=None, line=line, role_line=line)
                if pins:
                    rendered['disputed_hot_key'] = identity
            tape["rows"].append(rendered)
            seen.add(identity)

        def identities(occurrence):
            if occurrence.get('archive_only'):
                return []
            signature = group_context.epoch_life_signature(occurrence["row"])
            if not signature:
                return []
            if store is not None:
                return events.get(signature, ())
            exact_revision = ":edit:" in signature[0] or signature[0].endswith(":delete")
            return events.get(signature) or (revisions.get(signature[:2], [])
                                             if exact_revision else [])

        late_joins = {}
        if same and store is None:
            # A life write can finish AFTER its archive occurrence was already
            # selected. Keep the frozen archive bytes, but do not append it twice.
            archived_rows = {(r["archive_occurrence"]["offset"], r["archive_occurrence"]["sha256"]): r
                             for r in tape["rows"] if "archive_occurrence" in r}
            for occurrence in tape["residuals"]:
                if "row" in occurrence:
                    for eid in identities(occurrence):
                        if eid in hot:
                            seen.add(hot_key(hot[eid]))
                            archived = archived_rows.get((occurrence["offset"], occurrence["sha256"]))
                            # Keep the frozen append prefix intact. A receipt can
                            # now stand for actual speech only on an exact join,
                            # never by mid or by the revision-label fallback.
                            if (archived is not None and eid not in disputed_events
                                    and occurrence['row']['kind'] == 'message'
                                    and not (snapshot.get('shared_room') and hot[eid]['direction'] == 'out'
                                             and str(hot[eid].get('chat')) != str(chat_id))
                                    and eid in events.get(group_context.epoch_life_signature(occurrence['row']), ())):
                                late_joins[str(occurrence['offset'])] = _hot_row(hot[eid])
                            if archived is not None and (hot[eid].get("meta") or {}).get("logical_send"):
                                archived["logical_send"] = copy.deepcopy(
                                    (hot[eid].get("meta") or {}).get("logical_send"))
        if not same or store is not None:
            for row in ordered:
                identity = hot_key(row)
                proof = joined_proofs.get(identity)
                emit(row, joined=proof is not None, proof=proof)
        frozen_count = len(tape['rows'])
        if batch is None:
            batch = group_context.archive_occurrences(peer_id, cursor=tape["cursor"])
        held_before = list(old.get("held") or [])
        tape["held"] = []
        pending = batch["occurrences"]
        if store is None:
            pending = ([] if same else old.get("residuals", [])) + held_before + pending
        now, grace = time.time(), archive_grace_sec()
        deleted.update(int(o["row"].get("message_id") or 0) for o in pending
                       if "row" in o and o["row"].get("kind") == "deletion"
                       and o["row"].get("origin") == "live")
        for occurrence in pending:
            if "gap" in occurrence:
                if initial is not None and occurrence["end"] <= bootstrap["offset"]:
                    continue  # undecodable legacy archive is not asserted live
                tape["gaps"].append({k: occurrence[k] for k in ("offset", "end", "sha256", "gap")})
                tape["rows"].append(group_context.epoch_occurrence_row(occurrence))
                tape["residuals"].append(occurrence)
                continue
            raw = occurrence["row"]
            if raw.get("origin") != "live":
                continue
            if raw["kind"] not in ("message", "deletion"):
                continue
            state = pins.get(raw.get('message_id')) if raw['kind'] == 'message' else None
            if state:
                if state.deleted:
                    continue  # including Life-only tombstones and old residuals
                signature = group_context.epoch_life_signature(raw)
                if signature and signature[0] in state.sources:
                    if not state.disputed:
                        continue
                    occurrence = dict(occurrence, archive_only=True)
                elif not state.disputed and not raw.get('edited_at'):
                    continue  # an original superseded by a confirmed edit
            # A pinned historical receipt is evidence even when a signature
            # would otherwise borrow a Life event's coverage or scope.
            ids = identities(occurrence)
            if (initial is not None and occurrence["end"] <= bootstrap["offset"]
                    and ids and all(eid not in current_ids for eid in ids)):
                continue  # exact superseded historical revision, not coverage
            if not in_scope(raw):
                # The cursor advances across all topics. Retain live receipts
                # without selecting their text, so a later scope expansion can
                # recover failed life writes (including exact edit revisions).
                tape["residuals"].append(occurrence)
                continue
            if ids and any(eid in hot for eid in ids):
                reselect_for_scope = False
                for eid in ids:
                    if eid in hot:
                        # Joined by an occurrence that is itself in scope: the archive
                        # row proves the place even where the life row's key does not.
                        proof = {key: occurrence[key] for key in ("offset", "end", "sha256")}
                        identity = hot_key(hot[eid])
                        reselect_for_scope = reselect_for_scope or (
                            verdict_of(hot[eid], identity) == "out")
                        emit(hot[eid], joined=True, proof=proof)
                if reselect_for_scope:
                    # The row's scope_join is lost when a scope change replaces the tape.
                    # Keep its exact occurrence for reselection after the cursor has passed.
                    tape["residuals"].append(occurrence)
                continue
            current = lineage.get(int(raw.get("message_id") or 0), [])
            represented = bool(current) and all(eid in covered or eid in hot for eid in current)
            if ids and all(eid in covered or (eid not in current_ids and represented) for eid in ids):
                # Covered, or an exact superseded revision of a represented lineage. Per id:
                # Ouroboros topic 898, 15.11.2026 — 26 tombstones had two identical life
                # events (one current and folded, one not current) and stayed raw forever.
                continue
            own_send = raw["kind"] == "message" and raw.get("outgoing") is True
            if not ids and initial is None and not own_send and not occurrence.get('archive_only'):
                age = _occurrence_age(raw, now)
                if age is not None and -grace < age < grace:
                    # AbstractDL #126472, 15.11.2026: her moderation deletion reached the
                    # archive while its life write waited 11 s on a lock; the frozen tape
                    # rendered the raw deletion record beside the deleted text for the rest
                    # of the epoch. Wait for the life write instead of rendering raw now.
                    # Her own sends never wait: she must see what she already said even
                    # before its life write lands, or a racing turn could say it again.
                    tape["held"].append(occurrence)
                    continue
            # Ouroboros topic 898, 15.11.2026: a whole-room topic tape rendered 16 of her
            # replies from other topics as her turns in this topic (the life read covers this
            # place only, so they never join). Her words stay as evidence, not as her turn.
            elsewhere = (topic_id is not None and raw.get("topic_id") is not None
                         and raw.get("topic_id") != topic_id
                         and not (members is not None and raw.get("topic_id") in members)
                         and topic_id not in (raw.get("message_id"), raw.get("reply_to_message_id")))
            # A non-joining original of a disputed id is evidence too. Do not
            # stamp its raw receipt or prevent a subsequent exact Life join.
            display = (dict(occurrence, archive_only=True)
                       if state and state.view(raw).get('disputed') else occurrence)
            tape["rows"].append(group_context.epoch_occurrence_row(
                display, deleted_later=int(raw.get("message_id") or 0) in deleted,
                elsewhere=elsewhere))
            tape["residuals"].append(occurrence)
        for row in ordered:
            identity = hot_key(row)
            proof = joined_proofs.get(identity)
            emit(row, joined=proof is not None, proof=proof)
        if same and store is None and str(peer_id).startswith('-100'):
            # A send may exist in Life without its archive copy. The receipt
            # pass then appended its replies first. Order only this pass's
            # confirmed originals; older tape and residual slots stay intact.
            positions, paired, missing = [], [], []
            for i in range(frozen_count, len(tape['rows'])):
                row = tape['rows'][i]
                eid = (row.get('source') or {}).get('id')
                original = hot.get(eid) or {}
                mid = str(original.get('source_id') or '')
                if (original.get('ts') and original.get('source') == 'telegram'
                        and mid.isascii() and mid.isdecimal() and len(mid) <= 19
                        and str(original.get('chat')) == str(chat_id)):
                    positions.append(i)
                    (paired if row.get('scope_join') else missing).append(row)
            if paired and missing:
                # Preserve the recorded order of every pair even if clocks
                # straddle a second. Only weave in the unpaired originals.
                def number(item):
                    return int(item['source']['source_id'])
                missing.sort(key=number, reverse=True)
                additions = []
                for item in paired:
                    while missing and number(missing[-1]) < number(item):
                        additions.append(missing.pop())
                    additions.append(item)
                additions.extend(reversed(missing))
                for i, row in zip(positions, additions, strict=True):
                    tape['rows'][i] = row
        tape["cursor"], tape["seen_hot"] = batch["cursor"], sorted(seen)
        tape["incomplete_tail_bytes"] = batch.get("incomplete_tail_bytes", 0)
        archive_repair.project(tape, archive_compacts)
        # The current hot layer of the place by scope, counted on every pass whether or
        # not a row was selected on an earlier one. A row is counted by what the tape
        # shows: displayed and proved to be the place of the wake (`shown`; a row joined
        # by an in-scope occurrence or frozen before the room was proved is displayed
        # too), displayed because its key proves nothing (`unresolved`), or not
        # displayed (`out`). Counts and chars only; no text leaves this function.
        hot_scope = dict(policy=HOT_SCOPE if scoped else
                         ("whole_room" if whole_room else "unproven_room"),
                         shown_rows=len(snapshot["hot"]), unresolved_rows=0, out_rows=0, out_chars=0)
        if scoped:
            # A display warning changes the line, not the canonical hot key.
            shown_rows = tape['rows']
            if late_joins:
                from dialogue_projection import presentation_rows
                shown_rows = presentation_rows(dict(tape, late_joins=late_joins, removed_mids=deleted))
            shown = seen if store is not None else {
                _hot_key_of_rendered(row) for row in shown_rows if row.get("source")}
            hot_scope["shown_rows"] = 0
            for row in snapshot["hot"]:
                identity = hot_key(row)
                if identity in shown:
                    bucket = ("unresolved_rows" if verdict_of(row, identity) == "unknown"
                              else "shown_rows")
                    hot_scope[bucket] += 1
                else:
                    hot_scope["out_rows"] += 1
                    hot_scope["out_chars"] += len(str(row.get("line") or "")) + 1
        record["tape"] = tape
        if store is None or tape != old:
            _save_prepared(path_for(chat_id), record, receipt_hit if same else None)
        chars = max(sum(len(row[k]) + 1 for row in tape["rows"])
                    for k in ("line", "role_line")) + len(tape["summary"])
        cap = max_chars()
        selected = dict(tape, chat=str(chat_id), complete=not tape["gaps"]
                        and not tape["incomplete_tail_bytes"],
                        capacity=dict(chars=chars, cap=cap, within=cap <= 0 or chars <= cap))
        if record.get("envelope_key") == [tape["n"], tape["boundary"]]:
            selected["envelope"] = {k: record[k] for k in
                                    ("blocks", "n", "anchor", "frozen_at", "reason", "chars")}
        selected["dossier_accumulator"] = copy.deepcopy(record.get("dossier_accumulator") or {})
        selected["hot_scope"] = hot_scope
        if late_joins:
            selected['late_joins'] = late_joins
            # Archive append position is not the position of a late Life
            # confirmation. Only expose order for sources already in this view.
            visible = {r['source']['id'] for r in tape['rows'] if r.get('source')}
            visible.update(r['source']['id'] for r in late_joins.values())
            selected['life_order'] = [eid for eid in hot if eid in visible]
        if store is not None:
            selected['store_cut'] = cut
        # The append tape also contains superseded revisions and archive-only
        # evidence. Freeze the native addresses of *current* foldable events
        # beside the wake, not in `tape` or the reusable epoch document. Reuse
        # the revision election above; never read the journal again at render.
        eligible = memory_life.group_compact_rows(
            chat_id, compact_snapshot if store is not None else snapshot, lineage=lineage)
        selected["compact_ids"] = {
            str(mid): row["id"] for mid, row in eligible.items()
            if row['id'] not in disputed_events and (not scoped or verdict_of(row, hot_key(row)) == "in")}
        # A deletion may follow its frozen original by several passes, or
        # still be waiting for its Life counterpart. Never promote that original.
        if tape['residuals']:
            deleted = set(deleted)
            for occurrence in tape['residuals']:
                raw = occurrence.get('row') or {}
                if raw.get('kind') == 'deletion' and raw.get('origin') == 'live':
                    deleted.add(raw['message_id'])
            if deleted:
                removed = sorted({o['row']['message_id'] for o in tape['residuals']
                                  if 'row' in o and o['row']['message_id'] in deleted
                                  and in_scope(o['row'])})
                if removed:
                    selected['removed_mids'] = removed
                    for mid in removed:
                        event = hot.get(selected['compact_ids'].get(str(mid)))
                        if event and not str(event['source_id']).endswith(':delete'):
                            del selected['compact_ids'][str(mid)]
        if not whole_room:
            log.info("epoch hot scope [%s]: policy=%s shown=%d unresolved=%d out=%d out_chars=%d",
                     chat_id, hot_scope["policy"], hot_scope["shown_rows"],
                     hot_scope["unresolved_rows"], hot_scope["out_rows"],
                     hot_scope["out_chars"])
        if for_wake:
            # The full receipt ledger stays on disk for scope expansion, late joins
            # and repairs. A waiting wake never advances this cursor. Retain every
            # receipt that its frozen rows can refer to, including deleted rows.
            represented = {archive_repair.key(r["archive_occurrence"])
                           for r in selected["rows"] if r.get("archive_occurrence")}
            selected["residuals"] = [r for r in tape["residuals"]
                                     if archive_repair.key(r) in represented]
        return copy.deepcopy(selected)


# ------------------------------------------------------------------------------ рычаги


def enabled() -> bool:
    return str(os.getenv(LEVER) or "").strip().lower() in _ON


def rooms() -> tuple[str, ...]:
    return tuple(x.strip() for x in str(os.getenv(ROOMS) or "").split(",") if x.strip())


def room_enabled(chat_id) -> bool:
    """Комната под эпохой: рычаг включён И комната названа (или `*`)."""
    if not enabled() or chat_id is None:
        return False
    listed = rooms()
    return "*" in listed or str(chat_id) in listed


def applies(ctx) -> bool:
    """Эпоха применима к этому ctx: комната (не личка, не свой ход) из списка."""
    return bool(ctx is not None
                and not getattr(ctx, "is_dm", True)
                and getattr(ctx, "chat_id", None) is not None
                and room_enabled(getattr(ctx, "chat_id", None)))


def max_chars() -> int:
    try:
        return max(0, int(os.getenv(MAX_CHARS_ENV, str(DEFAULT_MAX_CHARS)) or 0))
    except ValueError:
        return DEFAULT_MAX_CHARS


def stable_title(title: str) -> bool:
    """Ярус едет в E? Решается по заголовку ярлыка; живые с тем же корнем — первыми."""
    import frame_layout  # noqa: PLC0415 — только ради split_title, без цикла импорта
    head = frame_layout.split_title(title)[0]
    if head.startswith(LIVE_PREFIXES):
        return False
    return head.startswith(STABLE_PREFIXES)


# ------------------------------------------------------------------------------- якорь


def anchor_for(chat_id) -> int | None:
    """message_id первой записи горячего окна memory_life — граница последней свёртки.

    Правки в горячем слое лежат отдельными записями с source_id вида
    `<mid>:edit:<ts>:<hash>` — берётся ведущее число. Нет записей или числа — якоря нет,
    и эпоха на этот ход не собирается (вызывающий идёт прежним путём и говорит об этом)."""
    try:
        import memory_life  # noqa: PLC0415
        for row in memory_life.hot_records(chat_id):
            sid = row.get("source_id") or (row.get("meta") or {}).get("source_id")
            head = str(sid or "").split(":", 1)[0].strip()
            if head.isdigit():
                return int(head)
    except Exception:
        log.debug("якорь эпохи не прочитался [%s]", chat_id, exc_info=True)
    return None


@contextlib.contextmanager
def bind(chat_id, anchor, *, refused: bool = False, tape: dict | None = None):
    """Привязать якорь, с которого раннер собрал ленту, к ходу: сборщик кадра читает его
    отсюда, а не считает заново (между снимком и ходом могла пройти свёртка).

    `refused=True` — раннер собрал ленту ПРЕЖНИМ окном (якоря нет, лента пуста или
    превысила предохранитель). 26.09 (ревью W1 S6): прежде это было неотличимо от «якорь
    не передали», сборщик считал якорь сам и подавал эпоху со справкой «лента с сообщения
    #якорь», хотя лента хода начиналась много позже, а между ними не было ни сводки, ни
    ленты."""
    if refused:
        value = (str(chat_id), None)
    else:
        value = (str(chat_id), int(anchor)) if anchor is not None else None
    token = _BOUND.set(value)
    tape_token = _TAPE.set((str(chat_id), copy.deepcopy(tape))
                           if tape is not None and not refused else None)
    try:
        yield
    finally:
        _TAPE.reset(tape_token)
        _BOUND.reset(token)


def bound_tape(chat_id) -> dict | None:
    """The exact detached tape selected for this wake, not later room state."""
    value = _TAPE.get()
    return value[1] if value is not None and value[0] == str(chat_id) else None


def bound_anchor(chat_id) -> int | None:
    value = _BOUND.get()
    if value is None or value[0] != str(chat_id) or value[1] is None:
        return None
    return int(value[1])


def refused(chat_id) -> bool:
    """Раннер собрал ленту этого хода прежним окном — эпоху подавать нельзя."""
    value = _BOUND.get()
    return value is not None and value[0] == str(chat_id) and value[1] is None


# ------------------------------------------------------------------------------ хранение


def _safe(chat_id) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]", "_", str(chat_id)) or "_"


def path_for(chat_id) -> Path:
    import forks_runtime
    store = forks_runtime.active()
    root = STORE if store is None else STORE / ('sql-' + store.incarnation)
    return root / f"{_safe(chat_id)}.json"


def load(chat_id) -> dict | None:
    try:
        raw = json.loads(path_for(chat_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception:
        log.exception("эпоха комнаты [%s] нечитаема — перезаморозка", chat_id)
        return None
    return raw if isinstance(raw, dict) else None


def _write_atomic(target: Path, text: str | bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    if isinstance(text, bytes):
        tmp.write_bytes(text)
    else:
        tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


def _stamp(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(ts if ts is not None else time.time()))


def _sha8(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:8]


def serve(chat_id, anchor: int, blocks: list[tuple[str, str, str]]) -> tuple[list[tuple[str, str, str]], dict]:
    selected = bound_tape(chat_id)
    if selected is not None and selected.get("envelope") is not None:
        # bind() has already detached this wake. No mutable room state can
        # contribute to its receipt, even if a newer epoch has been stored.
        require_servable(selected)
        return _served_envelope(selected, blocks, selected["envelope"])
    with tape_store_guard(chat_id):
        if selected is None:
            return _serve_legacy(chat_id, anchor, blocks)
        require_servable(selected)
        saved, hit = _read_for_prepare(chat_id)
        envelope = selected.get("envelope")
        key = [selected["n"], selected["boundary"]]
        if envelope is None and saved.get("envelope_key") == key:
            envelope = {k: copy.deepcopy(saved[k]) for k in
                        ("blocks", "n", "anchor", "frozen_at", "reason", "chars")}
        if envelope is None:
            envelope = dict(blocks=[list(b) for b in blocks], n=selected["n"],
                            anchor=selected["anchor"], frozen_at=selected["frozen_at"],
                            reason=selected["reason"], chars=sum(len(b) for _t, _k, b in blocks))
            # A delayed older wake may serve itself, never roll room storage back.
            current = saved.get("tape") or {}
            if [current.get("n"), current.get("boundary")] == key:
                saved.update(envelope, envelope_key=key)
                if saved.get("pending_id") == selected.get("flip_id"):
                    saved.pop("pending", None)
                _save_envelope(path_for(chat_id), saved, hit)
        selected["envelope"] = copy.deepcopy(envelope)
        return _served_envelope(selected, blocks, envelope)


def _served_envelope(selected, blocks, envelope):
    frozen = [tuple(item) for item in envelope["blocks"]]
    old = {t: b for t, _k, b in frozen}
    now = {t: b for t, _k, b in blocks}
    drift = {t: dict(frozen_chars=len(old.get(t, "")), current_chars=len(now.get(t, "")))
             for t in sorted(set(old) | set(now)) if old.get(t) != now.get(t)}
    receipt = {k: envelope[k] for k in ("n", "anchor", "frozen_at", "chars")}
    receipt.update(reason="reused", frozen_reason=envelope["reason"], drift=drift,
                   boundary=selected["boundary"], cursor=copy.deepcopy(selected["cursor"]),
                   selection=selected["selection"],
                   bootstrap_cursor=copy.deepcopy(selected["bootstrap_cursor"]))
    if any(row.get('disputed') for row in selected.get('rows', ())):
        receipt['disputed'] = True
    return frozen, receipt


def _serve_legacy(chat_id, anchor: int, blocks: list[tuple[str, str, str]]) -> tuple[list[tuple[str, str, str]], dict]:
    """Замороженные блоки E для (комната, якорь) и расписка.

    `blocks` — (ярлык, kind, текст блока) такими, какими они собрались бы СЕЙЧАС. Если для
    комнаты есть эпоха с тем же якорем — возвращаются ЕЁ блоки байт-в-байт, а расхождение с
    нынешними считается по ярусам (drift) и едет в расписку. Иначе эпоха замораживается
    заново: первая, по сдвигу якоря или по ручному перевороту (`pending`)."""
    saved = load(chat_id)
    now_sha = {title: _sha8(block) for title, _kind, block in blocks}
    now_chars = {title: len(block) for title, _kind, block in blocks}
    if (saved and int(saved.get("anchor") or -1) == int(anchor) and not saved.get("pending")
            and isinstance(saved.get("blocks"), list)):
        frozen = [(str(t), str(k), str(b)) for t, k, b in saved["blocks"]
                  if isinstance(b, str)]
        old_sha = {t: _sha8(b) for t, _k, b in frozen}
        old_chars = {t: len(b) for t, _k, b in frozen}
        drift = {}
        for title in sorted(set(old_sha) | set(now_sha)):
            if old_sha.get(title) != now_sha.get(title):
                drift[title] = {"frozen_chars": old_chars.get(title, 0),
                                "current_chars": now_chars.get(title, 0)}
        receipt = {"n": int(saved.get("n") or 0), "anchor": int(anchor),
                   "frozen_at": str(saved.get("frozen_at") or ""),
                   "reason": "reused", "frozen_reason": str(saved.get("reason") or ""),
                   "drift": drift, "chars": sum(old_chars.values())}
        return frozen, receipt
    n = int((saved or {}).get("n") or 0) + 1
    if not saved:
        reason = "first"
    elif saved.get("pending"):
        reason = "flip: " + str(saved.get("pending"))
    else:
        reason = f"anchor_moved: #{saved.get('anchor')} → #{anchor}"
    record = dict(saved or {})
    record.update({
        "v": SCHEMA, "chat": str(chat_id), "n": n, "anchor": int(anchor),
        "frozen_at": _stamp(), "reason": reason,
        "blocks": [[t, k, b] for t, k, b in blocks],
        "sha": {t: s for t, s in now_sha.items()},
        "chars": sum(now_chars.values()),
    })
    record.pop("pending", None)
    try:
        _write_atomic(path_for(chat_id), json.dumps(record, ensure_ascii=False, indent=1))
    except Exception:
        # Не записалось — эпоха всё равно едет (этот ход честный), но следующий ход
        # заморозит её снова под тем же номером: это видно в расписке по reason.
        log.exception("эпоха комнаты [%s] не записалась", chat_id)
    receipt = {"n": n, "anchor": int(anchor), "frozen_at": record["frozen_at"],
               "reason": reason, "frozen_reason": reason, "drift": {},
               "chars": record["chars"]}
    return list(blocks), receipt


def flip(chat_id, reason: str = "её слово") -> int:
    """Ручная граница: следующий ход заморозит эпоху заново под номером n+1.
    Возвращает номер будущей эпохи."""
    with tape_store_guard(chat_id):
        saved = load(chat_id) or {}
        saved.update(pending=str(reason or "её слово"), pending_id=uuid.uuid4().hex)
        saved.setdefault("n", 0)
        _write_atomic(path_for(chat_id), json.dumps(saved, ensure_ascii=False, indent=1))
        return max(int(saved["n"]), int((saved.get("tape") or {}).get("n") or 0)) + 1


# --------------------------------------------------------------------------- кадр: тексты


_OPEN_RE = re.compile(r"^<praxis_epoch n=\d+ anchor=#\d+ frozen=[^>]+>$")


def head(receipt: dict) -> str:
    """Открывающая шапка E — наши строки (объявляются прибору как собранные нами)."""
    return (f"<praxis_epoch n={int(receipt.get('n') or 0)} anchor=#{int(receipt.get('anchor') or 0)} "
            f"frozen={receipt.get('frozen_at') or '?'}>\n"
            "# Эпоха этой комнаты — замороженный документ\n"
            "Собран на границе свёртки и не меняется до следующей границы; то, что стало известно "
            "позже, стоит ниже — в ленте разговора и в живом хвосте кадра. Права проверяются при "
            "вызове руки, а не этим документом.\n")


CLOSE = "</praxis_epoch>"


def message(receipt: dict, blocks: list[tuple[str, str, str]]) -> str:
    return head(receipt) + "".join(b for _t, _k, b in blocks) + CLOSE


def live_note(receipt: dict) -> str:
    """Тело живого яруса-справки: номер, якорь, время заморозки и что уехало с тех пор."""
    lines = [f"эпоха {int(receipt.get('n') or 0)} · заморожена {receipt.get('frozen_at') or '?'} UTC · "
             f"лента с сообщения #{int(receipt.get('anchor') or 0)} · "
             f"причина заморозки: {receipt.get('frozen_reason') or receipt.get('reason') or '?'}"]
    if receipt.get("selection"):
        evidence = ('Отмеченные спорные версии, включая старые архивные правки, — только '
                    'свидетельства, не действующие договорённости. ' if receipt.get('disputed') else
                    'старый raw archive сохранён для адресного чтения, не объявлен покрытым '
                    'и автоматически не выбран. ')
        lines[0] = (f"эпоха {receipt['n']} · заморожена {receipt['frozen_at']} UTC · "
                    "полный текущий непокрытый канон жизни (ghosts сохранены); "
                    f"свидетельства архива отделены от реплик. {evidence}"
                    f"cursor={(receipt.get('cursor') or {}).get('offset', 0)} bytes; "
                    "message anchor — только ориентир, не фильтр.")
    drift = receipt.get("drift") or {}
    if drift:
        import frame_layout  # noqa: PLC0415
        parts = []
        for title, change in drift.items():
            headline = frame_layout.split_title(title)[0]
            delta = int(change.get("current_chars", 0)) - int(change.get("frozen_chars", 0))
            parts.append(f"{headline} ({'+' if delta >= 0 else ''}{delta} зн.)")
        lines.append("после заморозки изменились: " + "; ".join(parts)
                     + ". В эпохе — версия на момент заморозки; свежее достаётся руками "
                       "(recall, describe, group_context) и приедет со следующей эпохой.")
    else:
        lines.append("после заморозки ничего из замороженного не менялось.")
    lines.append("граница эпохи — свёртка этого места (memory_life); принудительно — "
                 "frame_epoch.flip(<комната>, причина).")
    return "\n".join(lines)


def activate(flag: bool) -> None:
    """Флаг хода «эпоха применяется»: сборщик выставляет его, решив про якорь; ярусы,
    собираемые ниже (досье), читают его отсюда, не меняя своих сигнатур."""
    _ACTIVE.set(bool(flag))


def active() -> bool:
    return bool(_ACTIVE.get())


def take(text: str | None, receipt: dict | None) -> None:
    """Сборщик кадра кладёт сюда готовое первое сообщение; голос забирает его."""
    _TAKEN.set((text, receipt) if text else None)


def taken() -> tuple[str, dict] | None:
    value = _TAKEN.get()
    return value if value and value[0] else None


def reset() -> None:
    _TAKEN.set(None)
    _ACTIVE.set(False)


# ------------------------------------------------------------------------------- CLI


def _main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "show":
        saved = load(argv[1])
        if not saved:
            print("эпохи нет:", path_for(argv[1]))
            return 1
        print(json.dumps({k: v for k, v in saved.items() if k != "blocks"}, ensure_ascii=False, indent=1))
        for t, _k, b in saved.get("blocks") or []:
            print(f"  - {t[:70]!r}: {len(b)} зн.")
        return 0
    if len(argv) >= 2 and argv[0] == "flip":
        n = flip(argv[1], " ".join(argv[2:]) or "рычаг")
        print(f"следующая эпоха комнаты {argv[1]}: {n}")
        return 0
    print("использование: frame_epoch.py show <chat> | flip <chat> [причина]")
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
