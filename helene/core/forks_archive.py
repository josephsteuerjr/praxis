"""Append-only group evidence. SQL holds the cold ledger, not the epoch file.

The Gate serializes archive and Life admissions. Startup verifies every physical
line, including already retired receipts. In service an append outside the Gate
is a fault: never 'repair' a surprising stat with a historical walk on a wake.
"""
from contextlib import contextmanager
import datetime
import hashlib
import json
import os
import stat

import group_context as gc


def init(db):
    import forks_archive_map as maps
    db.execute('''CREATE TABLE IF NOT EXISTS archive_head(
        peer TEXT PRIMARY KEY,size INTEGER,signature TEXT,retired INTEGER DEFAULT 0) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS archive_receipt(
        peer TEXT,offset INTEGER,end INTEGER,sha256 TEXT,topic INTEGER,mid INTEGER,
        reply INTEGER,body TEXT,key TEXT,pending INTEGER,revision INTEGER,joined TEXT,
        PRIMARY KEY(peer,offset)) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS archive_key ON archive_receipt(peer,key)')
    db.execute('CREATE INDEX IF NOT EXISTS archive_mid ON archive_receipt(peer,mid,offset)')
    db.execute('CREATE INDEX IF NOT EXISTS archive_disputed ON archive_receipt(peer,mid,offset) WHERE revision=4')
    db.execute('CREATE INDEX IF NOT EXISTS archive_reply ON archive_receipt(peer,reply,mid) WHERE reply IS NOT NULL')
    db.execute('CREATE INDEX IF NOT EXISTS archive_life ON ev(peer,mid) WHERE mid IS NOT NULL')
    for name in ('topic', 'mid', 'reply'):
        db.execute(f'''CREATE INDEX IF NOT EXISTS archive_pending_{name}
                       ON archive_receipt(peer,{name},offset) WHERE pending=1''')
        db.execute(f'''CREATE INDEX IF NOT EXISTS archive_joined_{name}
                       ON archive_receipt(peer,{name},offset) WHERE joined IS NOT NULL''')
    db.execute('''CREATE INDEX IF NOT EXISTS archive_joined_event
                  ON archive_receipt(joined) WHERE joined IS NOT NULL''')
    # Coverage and revision election can both retire a display proof. Invalidate
    # detached wakes even when neither their own place nor General changed.
    db.execute('''CREATE TRIGGER IF NOT EXISTS archive_retire AFTER UPDATE OF current,covered ON ev
                  WHEN OLD.current=1 AND OLD.covered=0 AND OLD.mid IS NOT NULL
                       AND (NEW.current=0 OR NEW.covered=1)
                  BEGIN UPDATE archive_receipt SET joined=NULL WHERE joined=OLD.id; END''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS archive_retire_cut AFTER UPDATE ON archive_receipt
                  WHEN (OLD.joined IS NOT NULL AND NEW.joined IS NULL)
                    OR (OLD.pending=1 AND NEW.pending=0 AND NEW.joined IS NULL)
                    OR (OLD.pending=0 AND NEW.pending=1 AND NEW.revision=1)
                  BEGIN UPDATE archive_head SET retired=retired+1 WHERE peer=OLD.peer; END''')
    db.execute('''CREATE INDEX IF NOT EXISTS archive_replay ON archive_receipt(
                  peer,(json_extract(body,'$.origin')='live') DESC,offset)
                  WHERE pending=1 AND revision=1''')
    maps.init(db)


def _signature(rec):
    return str(rec.get('source_id')), rec.get('direction'), rec.get('text')


def is_revision(row):
    """NewMessage can carry edit_date. Its stamped bare mid is still an original."""
    if row.get('origin') == 'live' and row['kind'] == 'message':
        signature = gc.epoch_life_signature(row)
        if signature and signature[0] == str(row['message_id']):
            return False
    return gc._is_archive_revision(row)


def _chat(peer, row):
    import telegram_topics
    topic = row.get('topic_id')
    return telegram_topics.TopicRoute(
        peer, None if topic == telegram_topics.GENERAL_TOPIC_ID else topic).conversation_id


def _winner(db, key):
    row = db.execute('''SELECT body,covered,place FROM ev INDEXED BY ev_winner
                        WHERE peer=? AND mid=? AND mid IS NOT NULL AND current=1''', key).fetchone()
    return (json.loads(row[0]), row[1], row[2]) if row else (None, False, None)


def was_disputed(db, peer, mid):
    return db.execute('SELECT 1 FROM archive_receipt INDEXED BY archive_disputed '
                      'WHERE peer=? AND mid=? AND revision=4 LIMIT 1', (str(peer), mid)).fetchone() is not None


def preserved_edit(db, peer, mid, source_id):
    rows = db.execute('SELECT body FROM archive_receipt INDEXED BY archive_disputed '
                      'WHERE peer=? AND mid=? AND revision=4', (str(peer), mid))
    return any(gc.epoch_life_signature(json.loads(body))[0] == source_id for body, in rows)


def disputed(db, peer, mid):
    """Pinned old evidence cannot be settled by merely finding its message id."""
    key = str(peer), mid
    rows = db.execute('SELECT body FROM archive_receipt INDEXED BY archive_disputed '
                      'WHERE peer=? AND mid=? AND revision=4', key).fetchall()
    if not rows:
        return False
    winner, _, _ = _winner(db, key)
    return unresolved(winner, (json.loads(row[0]) for row in rows))


def unresolved(winner, edits):
    """Both readers use the same election for a nonempty set of pinned edits."""
    from memory_provenance import _rank_fields, _revision_rank, telegram_revision_kind
    if not winner:
        return True
    kind = telegram_revision_kind(winner)
    if kind == 'delete':
        return False
    if kind != 'edit':
        return True
    rank = _revision_rank(winner)[1][:4]
    return any(_rank_fields('edit', r['edited_at'], int(r.get('revision_order') or 0), None)[:4] >= rank
               for r in edits)


def _newer_backfill(row, winner, place):
    """Backfill is not live speech. Only correct an existing same-place key,
    using Telegram timestamp/order, never a newly invented observation tie-break.
    """
    import memory_life as life
    import memory_provenance as proof
    if not winner or row['kind'] != 'message' or not row.get('edited_at'):
        return False
    if row.get('life_source') is not None or row.get('outgoing') or winner['direction'] != 'in':
        return False
    chat = _chat(row['peer_id'], row)
    if chat != winner['chat_id'] and life.place_key(chat) != place:
        return False
    _, old_rank = proof._revision_rank(winner)
    rank = proof._rank_fields('edit', row['edited_at'], int(row.get('revision_order') or 0), None)
    return rank[:4] > old_rank[:4]


def check_speech(db, key):
    """An archival-only deletion has no live receipt that replay could join.

    Never promote speech over it. A confirmed Life deletion is terminal in
    the election, so its delayed versions may still be recorded as evidence.
    """
    from memory_provenance import telegram_revision_kind
    if not key or not db.execute("SELECT 1 FROM archive_receipt INDEXED BY archive_mid "
                                 "WHERE peer=? AND mid=? AND json_extract(body,'$.kind')='deletion' "
                                 "AND json_extract(body,'$.origin') IS NOT 'live' LIMIT 1", key).fetchone():
        return
    winner, _, _ = _winner(db, key)
    if not winner or telegram_revision_kind(winner) != 'delete':
        raise RuntimeError('archive deletion without confirmed Life tombstone; reconcile offline')


def _restated_withdrawal(raw, winner):
    """A later live notice confirms removal, not a new display entitlement."""
    if not winner or raw['kind'] != 'deletion' or raw.get('origin') != 'live':
        return False
    conversion = (winner.get('meta') or {}).get('forks_conversion')
    if not isinstance(conversion, dict) or conversion.get('reason') != 'withdrawal':
        return False
    minimal = gc.epoch_life_signature(dict(kind='deletion', message_id=raw['message_id']))
    return (_signature(winner) == minimal and winner['actor'] == 'Telegram'
            and gc.epoch_life_signature(raw) == gc.epoch_life_signature(
                {k:v for k,v in raw.items() if k != 'life_source'}))


def note_life(db, rec):
    """Called inside the same transaction as ev.put; match bytes, not just mid."""
    from memory_provenance import telegram_message_key, telegram_revision_kind
    key = telegram_message_key(rec)
    if not key:
        return
    rows = db.execute('''SELECT offset,body,revision,pending,joined FROM archive_receipt
                         INDEXED BY archive_mid WHERE peer=? AND mid=?''', key).fetchall()
    if not rows:
        return
    winner, covered, place = _winner(db, key)
    superseded = telegram_revision_kind(winner) in ('edit', 'delete')
    for offset, body, revision, pending, joined in rows:
        raw = json.loads(body)
        if revision in (2, 4):  # pinned redundant deletion or archive evidence; never join/replay
            continue
        if _restated_withdrawal(raw, winner):
            waiting, display = False, None
        elif raw.get('origin') == 'backfill' and revision:
            waiting = _newer_backfill(raw, winner, place) and not preserved_edit(db, *key, gc.epoch_life_signature(raw)[0])
            display = None
        elif raw.get('origin') == 'live' and raw['kind'] in ('message', 'deletion'):
            signature = gc.epoch_life_signature(raw)
            waiting = pending and signature != _signature(rec) and not (not revision and superseded)
            display = winner['id'] if not covered and signature == _signature(winner) else None
        else:
            continue
        if (pending, joined) != (waiting, display):
            db.execute('UPDATE archive_receipt SET pending=?,joined=? WHERE peer=? AND offset=?',
                       (waiting, display, key[0], offset))


def _key(row):
    key = gc._line_key(row)
    if gc._is_archive_revision(row) and not is_revision(row):
        key += ('original',)  # a later real edit of identical bytes is distinct
    return json.dumps(key, ensure_ascii=False, separators=(',', ':'))


def _early_edit(db, peer, row, signature):
    """Recognise the old delayed-original writer, not a second display grant.

    The incoming line omitted the digest and reply label. Its id still bound
    the full payload. Never reinterpret a deletion, a second topic, a fresh
    append, or a stamp that doesn't agree with the actual archive fields.
    """
    import memory_life as life
    if (row['kind'] != 'message' or not row.get('edited_at') or row.get('outgoing')
            or not row.get('sender_name') or not signature or signature[1] != 'in'):
        return False
    raw = dict(row)
    raw.pop('life_source', None)
    if gc.epoch_life_signature(raw) != signature:
        return False
    mid, actor, stamp = row['message_id'], row['sender_name'], row['edited_at']
    chat, sid = _chat(peer, row), signature[0]
    matches = [json.loads(body) for body, in db.execute('''SELECT body FROM ev INDEXED BY archive_life
        WHERE peer=? AND mid=? AND mid IS NOT NULL AND json_extract(body,'$.source_id')=? LIMIT 2''',
        (peer, mid, sid))]
    if len(matches) != 1:
        return False
    rec, = matches
    payload = ' '.join(part for part in (row.get('media'), row.get('text')) if part)
    line = life.canonical_event_text(f'{actor} [edited #{mid} at {stamp}]: {payload}', 'in')
    return (rec['chat_id'] == chat and rec['actor'] == actor and rec['source'] == 'telegram'
            and rec['meta'].get('is_dm') is False and _signature(rec) == (sid, 'in', line)
            and rec.get('dedupe_key') == f'telegram:{chat}:{sid}:in'
            and life._epoch(rec['ts']) == life._epoch(stamp)
            and (rec['meta'].get('revision_order') or 0) == (row.get('revision_order') or 0))


def _put(db, peer, offset, raw, row, *, initial=False, historical=False):
    import forks_archive_map as maps
    from memory_provenance import telegram_revision_kind
    if not raw.endswith(b'\n') or not isinstance(row, dict) or not gc._valid_record(row, peer):
        raise RuntimeError('invalid or incomplete group archive: repair offline')
    mid = row.get('message_id')
    revision = is_revision(row)
    joined = None
    pending = row.get('origin') == 'live' and row['kind'] in ('message','deletion')
    if pending:
        signature = gc.epoch_life_signature(row)
        winner, covered, _ = _winner(db, (peer, mid))
        if _restated_withdrawal(row, winner):
            pending = False
        elif winner and signature == _signature(winner):
            joined = None if covered else winner['id']
            pending = False
        elif winner and not revision and telegram_revision_kind(winner) in ('edit', 'delete'):
            pending = False
        elif winner and signature:
            records = db.execute('''SELECT body FROM ev INDEXED BY archive_life
                                    WHERE peer=? AND mid=? AND mid IS NOT NULL''', (peer,mid))
            pending = not any(_signature(json.loads(r[0])) == signature for r in records)
            if pending and historical and revision and _early_edit(db, peer, row, signature):
                # The Life event keeps its original bytes, election and scope.
                # Do not lend the archive's scope via joined or trigger _replay.
                pending = False
                revision = 3  # record the exact exception for a dated cut
        if pending and not revision and was_disputed(db, peer, mid):
            pending = False  # delayed original cannot stand in for a disputed edit
    elif revision and row.get('origin') == 'backfill':
        winner, _, place = _winner(db, (peer, mid))
        pending = _newer_backfill(row, winner, place) and not preserved_edit(db, peer, mid, gc.epoch_life_signature(row)[0])
    db.execute('INSERT INTO archive_receipt VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
               (peer, offset, offset + len(raw), hashlib.sha256(raw).hexdigest(),
                row.get('topic_id'), mid, row.get('reply_to_message_id'), raw.decode('utf-8'),
                _key(row), int(pending), int(revision), joined))
    if initial:
        maps.observe(db, peer, row)
    else:
        maps.put(db, peer, offset, row)
    return pending and revision


def _head(store, peer, signature, invalidate):
    store.db.execute('''INSERT INTO archive_head(peer,size,signature) VALUES(?,?,?)
                        ON CONFLICT(peer) DO UPDATE SET size=excluded.size,signature=excluded.signature''',
                     (peer, signature[1], json.dumps(signature)))
    # Normal appends are allowed during an addressed turn. A pending revision
    # can displace selected speech *before* it joins Life, even with no prior ev.
    if invalidate:
        store._bump(store.resolve(peer))


def archives(groups):
    """Never let an unreadable archive look like a new suffix after activation."""
    try:
        mode = groups.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise RuntimeError('not a group directory')
    for directory in groups.iterdir():
        mode = directory.lstat().st_mode
        if stat.S_ISREG(mode):
            continue
        if not stat.S_ISDIR(mode):
            raise RuntimeError('unexpected archive directory entry')
        path = directory / 'archive.jsonl'
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise RuntimeError('not a regular archive')
        yield path


def startup(store, *, historical=False):
    """Check prefix by line identity and offset. Only a strict suffix is new."""
    import forks_archive_map as maps
    from forks_runtime import unique
    db = store.db
    with store.transaction():
        store.check()
        db.execute("UPDATE control SET status='loading'")
        prior = dict(db.execute('SELECT peer,size FROM archive_head'))
        import forks_dated
        if historical and forks_dated.receipt(store.root):
            historical = False  # restore only the pinned spellings below
        for path in archives(gc.GROUPS_DIR):
            before = gc._file_signature(path.stat())
            if not before[1]:
                continue
            with path.open('rb') as src:
                first = json.loads(src.readline().decode(), object_pairs_hook=unique)
                peer = gc._peer(first['peer_id'])
                if path != gc.archive_path(peer):
                    raise RuntimeError('archive belongs to another peer')
                size = prior.pop(peer, 0)
                receipts = db.execute('''SELECT offset,end,sha256,body FROM archive_receipt
                                         WHERE peer=? ORDER BY offset''', (peer,))
                offset = 0
                src.seek(0)
                for start, end, digest, body in receipts:
                    raw = src.readline()
                    if (start != offset or end != offset + len(raw) or end > size or
                            hashlib.sha256(raw).hexdigest() != digest or raw != body.encode()):
                        raise RuntimeError('archive prefix changed: rebuild offline')
                    offset = end
                if offset != size:
                    raise RuntimeError('archive receipt missing: rebuild offline')
                invalidate = False
                for raw in src:
                    row = json.loads(raw.decode(), object_pairs_hook=unique)
                    invalidate |= _put(db, peer, offset, raw, row, initial=not size,
                                       historical=historical)
                    offset += len(raw)
                if not size:
                    maps.seed(db, peer)
            if offset != before[1] or before != gc._archive_signature(peer):
                raise RuntimeError('archive changed during admission')
            _head(store, peer, before, invalidate)
        if prior:
            raise RuntimeError('group archive missing or truncated: rebuild offline')
        forks_dated.restore(store)
        store._ready()


def check(store, peer):
    store.check()
    row = store.db.execute('SELECT signature FROM archive_head WHERE peer=?', (str(peer),)).fetchone()
    sig = gc._archive_signature(peer)
    if (tuple(json.loads(row[0])) != sig if row else sig[1] != 0):
        raise RuntimeError('archive changed outside writer: reconcile offline')
    return sig


def store_cut(store, chat_id, peer_id):
    with store.lock:
        check(store, peer_id)
        row = store.db.execute('SELECT retired FROM archive_head WHERE peer=?', (str(peer_id),)).fetchone()
        return [store.incarnation, store.generation(chat_id), store.generation(peer_id), row[0] if row else 0]


def append(store, peer, row):
    from forks_runtime import _sync
    if not gc._valid_record(row, peer):
        raise ValueError('invalid group archive record')
    path = gc.archive_path(peer)
    raw = (json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False) + '\n').encode()
    with store.transaction():
        before = check(store, peer)
        db = store.db
        if db.execute('SELECT 1 FROM archive_receipt WHERE peer=? AND key=? LIMIT 1',
                      (peer, _key(row))).fetchone():
            return False
        db.execute("UPDATE control SET status='loading'")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a+b') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(before[1])
            actual = stream.read(len(raw)+1)
        if not before[1]:
            _sync(path)
        after = gc._archive_signature(peer)
        if (actual != raw or after[1] != before[1] + len(raw) or
                before[3] and after[2:4] != before[2:4]):
            raise RuntimeError('archive append unconfirmed: reconcile offline')
        invalidate = _put(db, peer, before[1], actual, json.loads(actual))
        _head(store, peer, after, invalidate)
        store._ready()
        return True


def latest(store, peer, mid):
    with store.lock:
        check(store, peer)
        rows = store.db.execute('''SELECT body FROM archive_receipt INDEXED BY archive_mid
                                   WHERE peer=? AND mid=? ORDER BY offset''', (peer, mid))
        return gc._archive_states(peer, message_id=mid, _full_history=True,
                                  records=(json.loads(r[0]) for r in rows))


def has_original(store, peer, mid, topic, sender, text, media):
    """An idempotent append alone does not prove which payload won the key."""
    with store.lock:
        check(store, peer)
        rows = store.db.execute('SELECT body FROM archive_receipt INDEXED BY archive_mid '
                                'WHERE peer=? AND mid=?', (peer, mid))
        for body, in rows:
            row = json.loads(body)
            if (row['kind'] == 'message' and row.get('origin') == 'live' and not is_revision(row)
                    and row['topic_id'] == topic and row['sender_id'] == sender
                    and row['text'] == text and row['media'] == media):
                return True
        return False


def deletion_chat(store, peer, mid, fallback):
    """Retire the original at its Life address. A volatile withdrawal in a
    second buffer must not mint a second winner for a legacy downgrade.
    """
    with store.lock:
        store.check()
        winner, _, _ = _winner(store.db, (str(peer), mid))
        return winner['chat_id'] if winner else fallback


def _replay(store, peer):
    """Repair live receipts first. A restored live row may make a previously
    archival correction eligible; a newer winner can also retire it again."""
    import memory_life as life
    while True:
        row = store.db.execute('''SELECT offset,body FROM archive_receipt INDEXED BY archive_replay
                                 WHERE peer=? AND pending=1 AND revision=1
                                 ORDER BY (json_extract(body,'$.origin')='live') DESC,offset LIMIT 1''',
                               (peer,)).fetchone()
        if not row:
            return
        offset, body = row
        raw = json.loads(body)
        sid, direction, line = gc.epoch_life_signature(raw)
        mid = str(raw['message_id'])
        deleted = raw['kind'] == 'deletion'
        if direction not in ('in', 'out') or not (sid == mid+':delete' if deleted else sid.startswith(mid+':edit:')):
            raise RuntimeError('unsupported live archive revision')
        chat = _chat(peer, raw)
        if deleted:
            chat = deletion_chat(store, peer, raw['message_id'], chat)
        if raw.get('origin') == 'backfill':
            winner, _, place = _winner(store.db, (peer, raw['message_id']))
            if not _newer_backfill(raw, winner, place) or store.resolve(chat) != place:
                raise RuntimeError('backfill correction no longer proved in place')
            # An archive-only alias must not move a live utterance into a
            # neighbouring topic after the historical binding was narrowed.
            chat = winner['chat_id']
        ts = datetime.datetime.fromisoformat(raw['deleted_at' if deleted else 'edited_at'].replace('Z','+00:00'))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.timezone.utc)
        life.record_message(chat, line, actor='Telegram' if deleted else raw['sender_name'],
                            direction=direction, source_id=sid, is_dm=False, ts=ts.timestamp(),
                            revision_order=raw.get('revision_order'),
                            dedupe_key=f'telegram:{chat}:{sid}:{direction}')
        if store.db.execute('SELECT pending FROM archive_receipt WHERE peer=? AND offset=?',
                            (peer,offset)).fetchone()[0]:
            raise RuntimeError('archive revision not confirmed by exact Life event')


@contextmanager
def cut_guard(store, peer_id):
    """No state write (or state file lock) on ordinary reads. Never invert
    the writer's state -> Gate order when recovery is required.
    """
    import memory_life as life
    peer = gc._peer(peer_id)
    with store.lock:
        check(store, peer)
        if not store.db.execute('''SELECT 1 FROM archive_receipt INDEXED BY archive_replay
                                   WHERE peer=? AND pending=1 AND revision=1 LIMIT 1''', (peer,)).fetchone():
            yield
            return
    with life._state_write_guard(peer), store.lock:
        check(store, peer)
        _replay(store, peer)
        yield


def batch(store, peer_id, topic_id, members, whole_room, *, in_scope):
    """Caller owns cut_guard through snapshot. No retired or neighboring
    evidence in a hot tape. Explicit expansion queries SQL afresh."""
    peer = gc._peer(peer_id)
    from forks_events import hot_row
    pending, display = {}, {}
    def fetch(column=None, value=None):
        index, condition, args = column or 'topic', '', (peer,)
        if column:
            condition = f' AND a.{column} IS ?'
            args = (peer, value)
        rows = store.db.execute(f'''SELECT offset,end,sha256,body FROM archive_receipt a
                                    INDEXED BY archive_pending_{index}
                                    WHERE a.peer=? AND pending=1{condition}''', args)
        for offset,end,digest,body in rows:
            raw = json.loads(body)
            if raw['kind'] == 'message':
                check_speech(store.db, (peer, raw['message_id']))
            pending[offset] = dict(offset=offset,end=end,sha256=digest,row=raw)
        # One small partial index per admissible scope. A receipt can prove
        # display across places, never ownership or permission to fold.
        rows = store.db.execute(f'''SELECT a.offset,a.end,a.sha256,a.body,e.body,e.unprovable
                                    FROM archive_receipt a INDEXED BY archive_joined_{index}
                                    CROSS JOIN ev e ON e.id=a.joined AND e.peer=a.peer AND e.mid=a.mid
                                    WHERE a.peer=? AND a.joined IS NOT NULL{condition}
                                      AND e.current=1 AND e.covered=0''', args)
        for offset, end, digest, body, event, unprovable in rows:
            row, rec = json.loads(body), json.loads(event)
            if (row.get('origin') != 'live' or not in_scope(row) or
                    gc.epoch_life_signature(row) != _signature(rec)):
                continue
            eid = rec['id']
            if eid not in display or offset < display[eid][1]['offset']:
                display[eid] = hot_row(rec, unprovable), dict(offset=offset, end=end, sha256=digest)
    if whole_room:
        fetch()
    else:
        for topic in {topic_id, *(members or ())}:
            fetch('topic', topic)
        if topic_id is not None:
            fetch('mid', topic_id)
            fetch('reply', topic_id)
    # Only the small cut-time exception index. These are archival witnesses,
    # never hot speech, coverage, a grant to replay, or a cross-topic join.
    for mid, offset, end, digest, body in store.db.execute(
            'SELECT mid,offset,end,sha256,body FROM archive_receipt INDEXED BY archive_disputed '
            'WHERE peer=? AND revision=4', (peer,)):
        raw = json.loads(body)
        if in_scope(raw) and disputed(store.db, peer, mid):
            pending[offset] = dict(offset=offset,end=end,sha256=digest,row=raw,archive_only=True)
    # Startup and admissions require complete lines. No legacy _LOCK acquisition
    # under Gate and no search backwards through a malformed physical tail.
    offset = check(store, peer)[1]
    tail = b''
    if offset:
        with gc.archive_path(peer).open('rb') as src:
            src.seek(max(0, offset - 4096))
            tail = src.read(min(offset, 4096))
    cursor = dict(offset=offset, tail_sha256=hashlib.sha256(tail).hexdigest())
    return dict(cursor=cursor, occurrences=[pending[k] for k in sorted(pending)], display=display)
