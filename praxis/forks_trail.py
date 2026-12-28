"""Physical Telegram reply edges, not a judgment about what a reply means.

The private places reader owns Store.lock, the pending-revision check and
both cursor and seed validation. Never enter a scope that can replay speech.
"""
from hashlib import sha256
import json

import forks_archive as archive
import forks_history as history
import group_context as gc
import memory_life as life


def _matches(row, hit):
    """Match both the producer's Life stamp and the payload it stamped."""
    mid, actor = str(row['message_id']), row['sender_name']
    sid, direction, line = hit['source_id'], hit['message_direction'], hit['text']
    if (row.get('origin') != 'live' or hit['source'] != 'telegram' or hit['actor'] != actor
            or direction != ('out' if row['outgoing'] else 'in')
            or ('life_source' in row and row['life_source'] != dict(source_id=sid, direction=direction, line=line))
            or gc.epoch_life_signature(row) != (sid, direction, line)):
        return False
    # NewMessage can carry edit_date, but the handler stamps a bare id.
    # Its optional quotation is not the reply address: only the physical
    # reply_to_message_id is. Old, unstamped replies lack a provable join.
    if sid == mid and direction == 'in':
        body = ' '.join(part for part in (row['media'], row['text']) if part)
        tail = (': ' + body).rstrip()
        if line == actor + tail:
            return True
        prefix = actor + ' (в ответ '
        return (row.get('reply_to_message_id') is not None and line.startswith(prefix)
                and line.endswith(')' + tail))
    return gc.epoch_life_signature(dict(row, life_source=None)) == (sid, direction, line)


def _confirmed(db, stream, peer, mid, hit, *, reply_to=None):
    """Read every revision of just this key, including cold or retired receipts.

    An edit can't change a reply's destination. Don't let an edit hide a
    conflicting route, or a later identical backfill erase a live witness.
    """
    rows = db.execute('''SELECT offset,end,sha256,body,topic,reply,pending
        FROM archive_receipt INDEXED BY archive_mid WHERE peer=? AND mid=? ORDER BY offset''',
        (peer, mid))
    route = best = payload = None
    relation = 'reply_id_match'
    witnessed = conflict = False
    for offset, end, digest, body, topic, reply, pending in rows:
        stream.seek(offset)
        raw = stream.read(end - offset)
        if (len(raw) != end - offset or sha256(raw).hexdigest() != digest or raw != body.encode()):
            raise RuntimeError('archive source bytes changed')
        row = json.loads(raw)
        if (not gc._valid_record(row, peer) or row.get('message_id') != mid
                or (row.get('topic_id'), row.get('reply_to_message_id')) != (topic, reply)):
            raise RuntimeError('archive receipt does not match original')
        if row['kind'] == 'topic':
            continue
        if (row['kind'] != 'message' or archive._chat(peer, row) != hit['chat']
                or (reply_to is not None and reply != reply_to)):
            return False
        if reply_to is not None:
            if row.get('reply_scope') not in (None, 'local'):
                return False
            if row.get('reply_scope') == 'local' and reply != topic:
                relation = 'telegram_reply'
        identity = topic, reply, row.get('sender_id'), row['outgoing']
        if route is not None and route != identity:
            return False
        route = identity
        rank = gc._state_rank(row, 0)
        value = row['sender_name'], row['text'], row['media']
        if best is None or rank > best:
            best, payload, witnessed, conflict = rank, value, False, False
        if rank == best:
            conflict |= value != payload
            witnessed |= not pending and _matches(row, hit)
    return relation if witnessed and not conflict else None


def replies(store, seed, *, before, take):
    """Newest indexed first. Probe only physical inbound edges to this id.

    Both messages, including her own, must still have exact Life and archive
    evidence in the same original chat. None means the seed lacks proof;
    an empty list means the verified seed has no confirmed replies here.
    """
    chat, db = seed['chat'], store.db
    if seed['source'] != 'telegram' or not life._GROUP_KEY.fullmatch(chat):
        return None
    peer = chat.partition('__topic__')[0]
    place = store.resolve(chat)
    view = history.View(chat, place, (chat,), (), {})
    key = db.execute('''SELECT e.mid FROM ev e JOIN history_item h ON h.eid=e.id
        WHERE e.id=? AND e.current=1 AND e.mid IS NOT NULL AND e.chat=? AND e.place=?
        AND h.chat=e.chat AND h.place=e.place AND h.version=?''',
        (seed['address'][5:], chat, place, seed['version'])).fetchone()
    if not key or not archive.check(store, peer)[1]:
        return None
    target, = key
    results = []
    with gc.archive_path(peer).open('rb') as stream:
        if not _confirmed(db, stream, peer, target, seed):
            return None
        rows = db.execute('''SELECT h.seq,h.eid,h.version,e.mid FROM (
            SELECT DISTINCT mid FROM archive_receipt INDEXED BY archive_reply
            WHERE peer=? AND reply=? AND mid IS NOT NULL AND mid!=?) a
            CROSS JOIN ev e INDEXED BY ev_winner ON e.peer=? AND e.mid=a.mid
                AND e.mid IS NOT NULL AND e.current=1
            CROSS JOIN history_item h ON h.eid=e.id AND h.chat=e.chat AND h.place=e.place
            WHERE e.chat=? AND e.place=? AND h.seq<? ORDER BY h.seq DESC''',
            (peer, target, target, peer, chat, place, before))
        for seq, eid, version, mid in rows:
            hit = history.open_source(store, view, 'life:' + eid, version)
            if not hit:
                raise RuntimeError('reply index does not match original')
            relation = _confirmed(db, stream, peer, mid, hit, reply_to=target)
            if relation:
                results.append((seq, dict(hit, direction='incoming', relation=relation)))
                if len(results) == take:
                    break
    archive.check(store, peer)
    return results
