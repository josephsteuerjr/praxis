"""Incremental projections of the physical group_context window.

The caller owns the archive transaction. Only an append and (once full) its
one eviction change the window. Statistics count observations; the search and
preview indexes instead hold elected states. Never forget a tombstone, edit
rank or ambiguous route just because its receipt left the window.
"""
from __future__ import annotations

import hashlib
import heapq
import json
from contextlib import contextmanager

import group_context as gc


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS gc_room(
 peer TEXT PRIMARY KEY, slots INTEGER DEFAULT 0, msgs INTEGER DEFAULT 0, edits INTEGER DEFAULT 0,
 topics INTEGER DEFAULT 0, people INTEGER DEFAULT 0, previews INTEGER DEFAULT 0) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gc_slot(
 peer TEXT, offset INTEGER, topic TEXT, stamp TEXT, title TEXT, msg INTEGER, mid INTEGER,
 sender TEXT, name TEXT, edited INTEGER, initial INTEGER, PRIMARY KEY(peer,offset)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_slot_mid ON gc_slot(peer,msg,offset);
CREATE INDEX IF NOT EXISTS gc_slot_topic ON gc_slot(peer,topic,stamp,offset);
CREATE INDEX IF NOT EXISTS gc_slot_title ON gc_slot(peer,topic,offset) WHERE title!='';
CREATE INDEX IF NOT EXISTS gc_slot_sender ON gc_slot(peer,sender,stamp,offset) WHERE sender IS NOT NULL;
CREATE INDEX IF NOT EXISTS gc_slot_first ON gc_slot(peer,topic,msg,offset) WHERE sender IS NOT NULL;
CREATE INDEX IF NOT EXISTS gc_slot_pair ON gc_slot(peer,topic,sender,offset) WHERE initial=1;
CREATE TABLE IF NOT EXISTS gc_topic(
 peer TEXT, topic TEXT, n INTEGER DEFAULT 0, msgs INTEGER DEFAULT 0, edits INTEGER DEFAULT 0,
 partners INTEGER DEFAULT 0, stamp TEXT DEFAULT '', PRIMARY KEY(peer,topic)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_topic_order ON gc_topic(peer,stamp,msgs,topic);
CREATE TABLE IF NOT EXISTS gc_person(
 peer TEXT, sender TEXT, n INTEGER DEFAULT 0, msgs INTEGER DEFAULT 0, edits INTEGER DEFAULT 0,
 partners INTEGER DEFAULT 0, stamp TEXT DEFAULT '', PRIMARY KEY(peer,sender)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_person_order ON gc_person(peer,msgs,stamp,sender);
CREATE TABLE IF NOT EXISTS gc_pair(
 peer TEXT, topic TEXT, sender TEXT, firstpos INTEGER, PRIMARY KEY(peer,topic,sender)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_pair_order ON gc_pair(peer,sender,firstpos);
CREATE TABLE IF NOT EXISTS gc_proof(
 peer TEXT, mid INTEGER, route TEXT, ambiguous INTEGER, deleted INTEGER, edit TEXT,
 PRIMARY KEY(peer,mid)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS gc_state(
 id INTEGER PRIMARY KEY, peer TEXT, mid INTEGER, topic TEXT, stamp TEXT, pos INTEGER,
 live INTEGER, safe INTEGER, body TEXT, UNIQUE(peer,mid,topic));
CREATE INDEX IF NOT EXISTS gc_said ON gc_state(peer,topic,safe,live,stamp,mid,pos);
CREATE TABLE IF NOT EXISTS gc_preview(
 peer TEXT, topic TEXT, stamp TEXT, mid INTEGER, PRIMARY KEY(peer,topic)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_preview_order ON gc_preview(peer,stamp,mid,topic);
CREATE TABLE IF NOT EXISTS gc_deleted(
 peer TEXT, topic TEXT, node INTEGER, data TEXT, PRIMARY KEY(peer,topic,node)) WITHOUT ROWID;
CREATE VIRTUAL TABLE IF NOT EXISTS gc_match USING fts5(pairs,tokenize='ascii',content='');
CREATE TABLE IF NOT EXISTS gc_tail(
 peer TEXT, tag TEXT, mid INTEGER, stamp TEXT, id INTEGER, PRIMARY KEY(peer,mid,tag)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_tail_order ON gc_tail(peer,tag,stamp,mid);
CREATE TABLE IF NOT EXISTS gc_multi(
 peer TEXT, tag TEXT, mid INTEGER, PRIMARY KEY(peer,tag,mid)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gc_multi_mid ON gc_multi(peer,mid);
CREATE TABLE IF NOT EXISTS gc_count(
 peer TEXT, tag TEXT, n INTEGER, PRIMARY KEY(peer,tag)) WITHOUT ROWID;
'''


def init(db):
    # executescript would commit the caller's transaction.
    for sql in _SCHEMA.split(';'):
        if sql.strip():
            db.execute(sql)


@contextmanager
def read(store, peer):
    import forks_archive
    with store.lock:
        forks_archive.check(store, peer)
        yield store.db


def _key(topic):
    return 'root' if topic is None else str(topic)


def _topic(key):
    return None if key == 'root' else int(key)


def _pair(db, peer, topic, sender):
    # Membership and first observation order come from logical messages, not
    # revisions. When the first receipt expires, attribution can change too.
    args = (peer, topic, sender)
    first = db.execute('''SELECT offset FROM gc_slot INDEXED BY gc_slot_pair WHERE peer=? AND topic=? AND sender=?
                          AND initial=1 ORDER BY offset LIMIT 1''', args).fetchone()
    if first:
        delta = db.execute('INSERT OR IGNORE INTO gc_pair VALUES(?,?,?,?)', (*args, first[0])).rowcount
        if not delta:
            db.execute('UPDATE gc_pair SET firstpos=? WHERE peer=? AND topic=? AND sender=?',
                       (first[0], *args))
    else:
        delta = -db.execute('DELETE FROM gc_pair WHERE peer=? AND topic=? AND sender=?', args).rowcount
    if delta:
        db.execute('UPDATE gc_topic SET partners=partners+? WHERE peer=? AND topic=?', (delta, peer, topic))
        db.execute('UPDATE gc_person SET partners=partners+? WHERE peer=? AND sender=?', (delta, peer, sender))


def _stats(db, peer, topic, sender, n, msgs, edits):
    db.execute('UPDATE gc_room SET slots=slots+?,msgs=msgs+?,edits=edits+? WHERE peer=?',
               (n, msgs, edits, peer))
    for table, key, value, total in [('gc_topic', 'topic', topic, 'topics'),
                                      ('gc_person', 'sender', sender, 'people')]:
        if value is None:
            continue
        args = peer, value
        if n > 0 and db.execute(f'INSERT OR IGNORE INTO {table}(peer,{key}) VALUES(?,?)', args).rowcount:
            db.execute(f'UPDATE gc_room SET {total}={total}+1 WHERE peer=?', (peer,))
        db.execute(f'''UPDATE {table} SET n=n+?,msgs=msgs+?,edits=edits+?,stamp=(
                        SELECT stamp FROM gc_slot INDEXED BY gc_slot_{key} WHERE peer=? AND {key}=?
                        ORDER BY stamp DESC,offset DESC LIMIT 1) WHERE peer=? AND {key}=?''',
                   (n, msgs, edits, *args, *args))
        if n < 0 and db.execute(f'DELETE FROM {table} WHERE peer=? AND {key}=? AND n=0', args).rowcount:
            db.execute(f'UPDATE gc_room SET {total}={total}-1 WHERE peer=?', (peer,))
    if msgs:
        _pair(db, peer, topic, sender)


def _evict(db, peer):
    row = db.execute('SELECT * FROM gc_slot WHERE peer=? ORDER BY offset LIMIT 1', (peer,)).fetchone()
    db.execute('DELETE FROM gc_slot WHERE peer=? AND offset=?', (peer, row['offset']))
    topic, mid = row['topic'], row['msg']
    _stats(db, peer, topic, row['sender'], -1, -row['initial'], -row['edited'])
    if row['initial']:
        nxt = db.execute('''SELECT offset,sender FROM gc_slot INDEXED BY gc_slot_first WHERE peer=? AND topic=? AND msg=?
                            AND sender IS NOT NULL ORDER BY offset LIMIT 1''', (peer, topic, mid)).fetchone()
        if nxt:
            db.execute('UPDATE gc_slot SET initial=1 WHERE peer=? AND offset=?', (peer, nxt[0]))
            _stats(db, peer, topic, nxt[1], 0, 1, 0)
    return mid


def _proof(db, peer, mid, row):
    record = db.execute('SELECT route,ambiguous,deleted,edit FROM gc_proof WHERE peer=? AND mid=?',
                        (peer, mid)).fetchone()
    route, ambiguous, deleted, edit = record or (None, 0, 0, None)
    if row['kind'] == 'deletion':
        deleted = 1
    else:
        topic = _key(row.get('topic_id'))
        route = route or topic
        ambiguous = ambiguous or topic != route
        if row.get('edited_at'):
            rank = gc._state_rank(row, 0)[:3]
            if not edit or rank > tuple(json.loads(edit)):
                edit = json.dumps(rank)
    db.execute('INSERT OR REPLACE INTO gc_proof VALUES(?,?,?,?,?,?)',
               (peer, mid, route, ambiguous, deleted, edit))


def observe(db, peer, row):
    """Keep route, edit and deletion proof across the entire ledger, in order."""
    if row['kind'] != 'topic':
        _proof(db, peer, row['message_id'], row)


def _slot(db, peer, offset, row):
    topic = _key(row.get('topic_id'))
    stamp = str(row.get('deleted_at') or row.get('edited_at') or row.get('timestamp') or '')
    title = gc._real_title(row.get('title') or row.get('topic_title'))[:500]
    mid = row.get('message_id') if row['kind'] != 'topic' else None
    sender = name = None
    initial = edited = 0
    if row['kind'] == 'message':
        name = row['sender_name']
        sender = str(row['sender_id']) if row.get('sender_id') is not None else 'name:' + (name or 'unknown').casefold()
        edited = int(bool(row.get('edited_at')))
        initial = int(not db.execute('''SELECT 1 FROM gc_slot INDEXED BY gc_slot_first WHERE peer=? AND topic=? AND msg=?
                                        AND sender IS NOT NULL LIMIT 1''', (peer, topic, mid)).fetchone())
    db.execute('INSERT INTO gc_slot VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (peer, offset, topic, stamp, title, mid, row.get('message_id'), sender, name, edited, initial))
    return mid, topic, sender, initial, edited


def seed(db, peer):
    """First admission only, in the same transaction as observe and receipts.

    No intermediate cut can be read. Only materialize the final physical window,
    elect each id once and derive statistics from the surviving observations.
    The lower bound uses just offsets; don't sort or buffer the message bodies.
    """
    start, = db.execute('''SELECT min(offset) FROM (SELECT offset FROM archive_receipt
                           WHERE peer=? ORDER BY offset DESC LIMIT ?)''', (peer, gc.MAX_READ_RECORDS)).fetchone()
    for offset, body in db.execute('''SELECT offset,body FROM archive_receipt
                                      WHERE peer=? AND offset>=? ORDER BY offset''', (peer, start)):
        _slot(db, peer, offset, json.loads(body))
    db.execute('''INSERT INTO gc_pair SELECT peer,topic,sender,min(offset) FROM gc_slot
                  WHERE peer=? AND initial=1 GROUP BY peer,topic,sender''', (peer,))
    for table, field, condition in [('gc_topic', 'topic', ''), ('gc_person', 'sender', 'AND sender IS NOT NULL')]:
        db.execute(f'''INSERT INTO {table} SELECT peer,{field},count(*),sum(initial),sum(edited),
                        (SELECT count(*) FROM gc_pair p WHERE p.peer=s.peer AND p.{field}=s.{field}),
                        max(stamp) FROM gc_slot s WHERE peer=? {condition} GROUP BY peer,{field}''', (peer,))
    db.execute('''INSERT INTO gc_room(peer,slots,msgs,edits,topics,people)
                  SELECT ?,count(*),sum(initial),sum(edited),
                      (SELECT count(*) FROM gc_topic WHERE peer=?),
                      (SELECT count(*) FROM gc_person WHERE peer=?)
                  FROM gc_slot WHERE peer=?''', (peer, peer, peer, peer))
    for mid, in db.execute('''SELECT DISTINCT msg FROM gc_slot INDEXED BY gc_slot_mid
                              WHERE peer=? AND msg IS NOT NULL ORDER BY msg''', (peer,)):
        _elect(db, peer, mid, initial=True)
    db.execute('''INSERT INTO gc_preview SELECT t.peer,t.topic,s.stamp,s.mid
                  FROM gc_topic t CROSS JOIN gc_state s WHERE t.peer=? AND s.id=(
                      SELECT id FROM gc_state WHERE peer=t.peer AND topic=t.topic AND safe=1 AND live=1
                      ORDER BY stamp DESC,mid DESC LIMIT 1)''', (peer,))
    db.execute('UPDATE gc_room SET previews=(SELECT count(*) FROM gc_preview WHERE peer=?) WHERE peer=?',
               (peer, peer))


def put(db, peer, offset, row):
    """Hot append or a new suffix of a verified prefix."""
    slots = db.execute('SELECT slots FROM gc_room WHERE peer=?', (peer,)).fetchone()
    if not slots:
        db.execute('INSERT INTO gc_room(peer) VALUES(?)', (peer,))
    moved = set()
    if slots and slots[0] >= gc.MAX_READ_RECORDS:
        moved.add(_evict(db, peer))
    mid, topic, sender, initial, edited = _slot(db, peer, offset, row)
    _stats(db, peer, topic, sender, 1, initial, edited)
    if mid is not None:
        observe(db, peer, row)
        moved.add(mid)
    for message in moved - {None}:
        _elect(db, peer, message)


def _hay(row):
    return ' '.join(str(row.get(key) or '') for key in ('text', 'media', 'sender_name')).casefold().replace('ё', 'е')


def _pairs(peer, text):
    # FTS phrase over overlapping bigrams = substring including a two-letter
    # term. No stemming, separator interpretation or SQLite case conversion.
    # Include the peer in each posting so unrelated rooms never become hits.
    prefix = peer.encode().hex() + 'x'
    return ' '.join(prefix + text[i:i+2].encode().hex() for i in range(len(text)-1))


def _elect(db, peer, mid, *, initial=False):
    # Reuse the canonical election (including unknown-deletion merges), but
    # only over the receipts of this Telegram id, never the room's archive.
    route, ambiguous, deleted, edit = db.execute(
        'SELECT route,ambiguous,deleted,edit FROM gc_proof WHERE peer=? AND mid=?', (peer, mid)).fetchone()
    proof = gc._ArchiveIndex()
    if deleted:
        proof.deleted.add(mid)
    if edit:
        proof.edits[mid] = tuple(json.loads(edit))
    positions = {}

    def records():
        for offset, body in db.execute('''SELECT s.offset,a.body FROM gc_slot s INDEXED BY gc_slot_mid CROSS JOIN archive_receipt a
            ON a.peer=s.peer AND a.offset=s.offset WHERE s.peer=? AND s.msg=? ORDER BY s.offset''', (peer, mid)):
            row = json.loads(body)
            positions.setdefault(row.get('topic_id'), offset)
            yield row

    states = gc._archive_states(peer, records=records(), archive_index=proof,
                                suppress_deleted=True, annotate_old_deletions=True)
    changed = set()
    previous = () if initial else db.execute('SELECT id,topic,live,body,safe FROM gc_state WHERE peer=? AND mid=?',
                                             (peer, mid)).fetchall()
    for sid, topic, live, body, safe in previous:
        if live:
            db.execute("INSERT INTO gc_match(gc_match,rowid,pairs) VALUES('delete',?,?)",
                       (sid, _pairs(peer, _hay(json.loads(body)))))
        elif safe:
            _Deleted(db, peer, topic).change(json.loads(body)['timestamp'], mid, None)
        changed.add(topic)
    if previous:
        db.execute('DELETE FROM gc_state WHERE peer=? AND mid=?', (peer, mid))
    tail = {}
    for (topic, _), row in states.items():
        live = row['kind'] == 'message'
        safe = not ambiguous or (not live and not row.get('outside_window'))
        key = _key(topic)
        stamp = row['timestamp']
        sid = db.execute('''INSERT INTO gc_state(peer,mid,topic,stamp,pos,live,safe,body)
                            VALUES(?,?,?,?,?,?,?,?)''', (peer, mid, key, stamp, positions[topic], live,
                                                        safe, json.dumps(row, ensure_ascii=False))).lastrowid
        if live:
            db.execute('INSERT INTO gc_match(rowid,pairs) VALUES(?,?)', (sid, _pairs(peer, _hay(row))))
        elif safe:
            _Deleted(db, peer, key).change(stamp, mid, positions[topic])
        if not row.get('outside_window'):
            _tail_tags(tail, key, mid, row.get('reply_to_message_id'), stamp, sid)
        changed.add(key)
    _set_tail(db, peer, mid, tail, initial=initial)
    if initial:
        return
    for key in changed:
        args = peer, key
        newest = db.execute('''SELECT stamp,mid FROM gc_state WHERE peer=? AND topic=? AND safe=1 AND live=1
                               ORDER BY stamp DESC,mid DESC LIMIT 1''', args).fetchone()
        if newest:
            delta = db.execute('INSERT OR IGNORE INTO gc_preview VALUES(?,?,?,?)', (*args, *newest)).rowcount
            if not delta:
                db.execute('UPDATE gc_preview SET stamp=?,mid=? WHERE peer=? AND topic=?', (*newest, *args))
        else:
            delta = -db.execute('DELETE FROM gc_preview WHERE peer=? AND topic=?', args).rowcount
        if delta:
            db.execute('UPDATE gc_room SET previews=previews+? WHERE peer=?', (delta, peer))


def search(db, peer, query, terms, wanted, cap, excluded, safe, *, hidden=()):
    phrase = str(query or '').strip().casefold().replace('ё', 'е')
    expression = ' OR '.join('"' + _pairs(peer, term) + '"' for term in terms)

    def ranked():
        for topic, mid, stamp, verified, raw in db.execute('''SELECT s.topic,s.mid,s.stamp,s.safe,s.body
            FROM gc_match CROSS JOIN gc_state s ON s.id=gc_match.rowid
            WHERE gc_match MATCH ? AND s.peer=? AND s.live=1''', (expression, peer)):
            topic = _topic(topic)
            if mid in hidden or (safe and not verified) or topic in excluded or (wanted is not None and wanted != topic):
                continue
            row = json.loads(raw)
            hay = _hay(row)
            hits = sum(hay.count(term) for term in terms)
            if hits:
                yield hits + (3 if phrase and phrase in hay else 0), stamp, mid, topic or 0, row

    return [item[-1] for item in heapq.nlargest(cap, ranked(), key=lambda x: x[:-1])]


def _tail_tags(tail, key, mid, reply, stamp, sid):
    # Each tag counts an id once. The last matching route wins, as in
    # context_rows' dict comprehension. 'n' includes root and direct replies.
    row = stamp, sid
    tail['*'] = tail['t'+key] = row
    for branch in {key, str(mid), str(reply) if reply else key}:
        tail['n'+branch] = row


def _set_tail(db, peer, mid, tail, *, initial=False):
    old = set()
    if not initial:
        old = {r[0] for r in db.execute('SELECT tag FROM gc_tail WHERE peer=? AND mid=?', (peer, mid))}
        db.execute('DELETE FROM gc_tail WHERE peer=? AND mid=?', (peer, mid))
    # Separately count the intersections needed for an expanded place. Most
    # ids have exactly one topic, but competing originals need not have one.
    def counts(tags):
        for tag in tags:
            yield tag
            if tag.startswith('t'):
                for narrow in tags:
                    if narrow.startswith('n') and tag[1:] != narrow[1:]:
                        yield narrow+':'+tag
    was, now = set(counts(old)), set(counts(tail))
    db.executemany('INSERT INTO gc_tail VALUES(?,?,?,?,?)',
                   ((peer, tag, mid, stamp, sid) for tag, (stamp, sid) in tail.items()))
    db.executemany('''INSERT INTO gc_count VALUES(?,?,1)
                      ON CONFLICT(peer,tag) DO UPDATE SET n=n+1''', ((peer, tag) for tag in now-was))
    for tag in was-now:
        db.execute('UPDATE gc_count SET n=n-1 WHERE peer=? AND tag=?', (peer, tag))
        db.execute('DELETE FROM gc_count WHERE peer=? AND tag=? AND n=0', (peer, tag))
    if sum(t.startswith('t') for t in old) > 1:
        db.execute('DELETE FROM gc_multi WHERE peer=? AND mid=?', (peer, mid))
    if sum(t.startswith('t') for t in tail) > 1:
        db.executemany('INSERT INTO gc_multi VALUES(?,?,?)', ((peer, tag, mid) for tag in tail))


def context(db, peer, wanted, members, whole, cap):
    """Return the union of bounded candidate tails, pinned root and exact totals."""
    narrow = 'n'+_key(wanted)
    extra = {'t'+_key(t) for t in (members or ()) if t != wanted}
    tags = {narrow, '*'} if whole else {narrow, *extra}

    def count(tag):
        row = db.execute('SELECT n FROM gc_count WHERE peer=? AND tag=?', (peer, tag)).fetchone()
        return row[0] if row else 0

    own = count(narrow)
    total = count('*') if whole else own + sum(count(t)-count(narrow+':'+t) for t in extra)
    # A second unedited route for the same id can change both the elected
    # timestamp and the overlap. Correct those collisions only, not history.
    conflicts = set()
    if len(tags) > 1:
        for tag in tags-{'*'}:
            conflicts.update(r[0] for r in db.execute('SELECT mid FROM gc_multi WHERE peer=? AND tag=?',
                                                     (peer, tag)))
    selected = {}
    for mid in conflicts:
        copies = {k: (pos, raw) for k, pos, raw in db.execute('''SELECT tag,s.pos,s.body FROM gc_tail t
                     CROSS JOIN gc_state s ON t.id=s.id WHERE t.peer=? AND t.mid=?''', (peer, mid)) if k in tags}
        if not whole and narrow not in copies:
            total -= len(copies)-1
        if copies:
            row = json.loads(max(copies.values())[1])
            if narrow in copies and not (row.get('topic_id') == wanted or wanted is not None and
                                         wanted in (row['message_id'], row.get('reply_to_message_id'))):
                own -= 1
            selected[mid] = row
    for tag in tags:
        rows = db.execute('''SELECT t.mid,s.body FROM gc_tail t CROSS JOIN gc_state s ON t.id=s.id
                             WHERE t.peer=? AND t.tag=? ORDER BY t.stamp DESC,t.mid DESC''', (peer, tag))
        got = 0
        for mid, raw in rows:
            if mid not in conflicts:
                selected[mid] = json.loads(raw)
                got += 1
                if got == cap:
                    break
    if wanted is not None and wanted not in selected:
        root = db.execute('''SELECT body FROM gc_tail t JOIN gc_state s ON t.id=s.id
                             WHERE t.peer=? AND t.mid=? AND t.tag='*' ''', (peer, wanted)).fetchone()
        if root:
            selected[wanted] = json.loads(root[0])
    return selected, own, total


def count(db, peer, field='msgs'):
    stats = db.execute('SELECT * FROM gc_room WHERE peer=?', (peer,)).fetchone()
    return stats[field] if stats else 0


def _title(db, peer, key):
    result = db.execute('''SELECT title FROM gc_slot INDEXED BY gc_slot_title WHERE peer=? AND topic=? AND title!=''
                           ORDER BY offset DESC LIMIT 1''', (peer, key)).fetchone()
    return result[0] if result else ''


def title(db, peer, key):
    # The old public lookup is scoped to the exported map's retained topics.
    value = _title(db, peer, key)
    if value and count(db, peer, 'topics') > gc.MAX_MAP_TOPICS:
        included = db.execute('''SELECT 1 FROM (SELECT topic FROM gc_topic WHERE peer=?
                              ORDER BY stamp DESC,msgs DESC,topic DESC LIMIT ?) WHERE topic=?''',
                              (peer, gc.MAX_MAP_TOPICS, key)).fetchone()
        if not included:
            return ''
    return value


def _last(db, peer, column, key, field):
    # An observation with no id/name advances last_timestamp but leaves the
    # field at its previous running maximum. Only the explicit export needs it.
    # In descending rank, the running maxima are successive record-low offsets.
    before = None
    for offset, value in db.execute(f'''SELECT offset,{field} FROM gc_slot INDEXED BY gc_slot_{column}
            WHERE peer=? AND {column}=? ORDER BY stamp DESC,offset DESC''', (peer, key)):
        if before is None or offset < before:
            if value:
                return value
            before = offset
    return None


def topics(db, peer, limit, *, export=False):
    items = {}
    for key, stamp, msgs, edits, partners in db.execute('''SELECT topic,stamp,msgs,edits,partners
        FROM gc_topic WHERE peer=? ORDER BY stamp DESC,msgs DESC,topic DESC LIMIT ?''',
        (peer, min(limit, gc.MAX_MAP_TOPICS))):
        item = dict(topic_id=_topic(key), title=_title(db, peer, key), message_count=msgs,
                    revision_count=edits, participant_count=partners, last_timestamp=stamp)
        if export:
            item['participants'] = [r[0] for r in db.execute('''SELECT sender FROM gc_pair
                WHERE peer=? AND topic=? ORDER BY sender LIMIT ?''', (peer, key, gc.MAX_TOPIC_PARTICIPANTS))]
            item['last_message_id'] = _last(db, peer, 'topic', key, 'mid')
        items[key] = item
    return items


def branches(db, peer):
    result = {}
    for key, in db.execute("SELECT topic FROM gc_topic WHERE peer=? AND msgs>0 AND topic!='root'", (peer,)):
        branch = int(key)
        row = db.execute('''SELECT topic FROM gc_slot INDEXED BY gc_slot_mid WHERE peer=? AND msg=? AND sender IS NOT NULL
                            ORDER BY offset DESC LIMIT 1''', (peer, branch)).fetchone()
        if row and row[0] != key:
            result[branch] = _topic(row[0])
    return dict(sorted(result.items()))


class _Deleted:
    """Order-statistic treap for 'newer but deleted' preview annotations.

    One leaf message per tombstone; node 0 points at the root. Aggregate
    (count, first three by archive order) on each subtree. A topic with an
    arbitrarily long deleted suffix still needs just one search path to
    annotate a pick. All writer operations are in the receipt transaction.
    """
    def __init__(self, db, peer, topic):
        self.db, self.args = db, (peer, topic)

    def _get(self, node):
        row = self.db.execute('SELECT data FROM gc_deleted WHERE peer=? AND topic=? AND node=?',
                              (*self.args, node)).fetchone()
        return json.loads(row[0]) if row else None

    def _set(self, node, data):
        if data is None:
            self.db.execute('DELETE FROM gc_deleted WHERE peer=? AND topic=? AND node=?', (*self.args, node))
        else:
            self.db.execute('INSERT OR REPLACE INTO gc_deleted VALUES(?,?,?,?)',
                            (*self.args, node, json.dumps(data)))

    def _save(self, key, pos, left, right):
        self._set(key[1], [key, pos, left, right])
        total = 1 + sum(child[1] for child in (left, right) if child)
        first = [[pos, key[1], 0]] + [item for child in (left, right) if child for item in child[2]]
        return [key[1], total, sorted(first)[:3]]

    def _split(self, tree, key):
        if not tree:
            return None, None
        pivot, pos, left, right = self._get(tree[0])
        if key == pivot:
            self._set(pivot[1], None)
            return left, right
        if key < pivot:
            a, b = self._split(left, key)
            return a, self._save(pivot, pos, b, right)
        a, b = self._split(right, key)
        return self._save(pivot, pos, left, a), b

    def _join(self, left, right):
        if not left or not right:
            return left or right
        def priority(child):
            return hashlib.sha256(str(child[0]).encode()).digest()
        if priority(left) > priority(right):
            pivot, pos, a, b = self._get(left[0])
            return self._save(pivot, pos, a, self._join(b, right))
        pivot, pos, a, b = self._get(right[0])
        return self._save(pivot, pos, self._join(left, a), b)

    def change(self, stamp, mid, pos):
        key = [stamp, mid]
        left, right = self._split(self._get(0), key)
        if pos is not None:
            left = self._join(left, self._save(key, pos, None, None))
        self._set(0, self._join(left, right))

    def newer(self, stamp, mid):
        tree, total, first = self._get(0), 0, []
        while tree:
            pivot, pos, left, right = self._get(tree[0])
            if pivot <= [stamp, mid]:
                tree = right
                continue
            total += 1 + (right[1] if right else 0)
            first.append([pos, pivot[1], 0])
            if right:
                first.extend(right[2])
            tree = left
        return total, sorted(first)[:3]


def _preview_line(db, peer, key, pick, artifacts):
    topic = _topic(key)
    place = 'root' if topic is None else ('reply thread' if topic in artifacts else 'topic') + ' #' + key
    # All live rows newer than this pick were quoted above (at most six).
    args = (peer, key, *gc._when_said(pick))
    total, hidden = _Deleted(db, peer, key).newer(*gc._when_said(pick))
    for pos, mid in db.execute('''SELECT pos,mid FROM gc_state INDEXED BY gc_said
            WHERE peer=? AND topic=? AND safe=1 AND live=1 AND (stamp,mid)>(?,?)''', args):
        hidden.append([pos, mid, 1])
        total += 1
    rows = [dict(message_id=mid, kind='message' if live else 'deletion')
            for _, mid, live in sorted(hidden)[:3]]
    item = gc._archive_view(db, peer, pick)
    if item['kind'] == 'deletion':
        return f"{gc._PREVIEW_MARK}[{place}; message #{item['message_id']}; deleted]"
    return gc._preview_base_line(item, place) + gc._hidden_note(rows, total=total)


def previews(db, peer, current_members, quoted, artifacts):
    excluded = {_key(t) for t in current_members}
    total = count(db, peer, 'previews') - sum(bool(db.execute(
        'SELECT 1 FROM gc_preview WHERE peer=? AND topic=?', (peer, key)).fetchone()) for key in excluded)
    picks = []
    # Each quoted message can displace the leader of at most one safe topic.
    for key, in db.execute('''SELECT topic FROM gc_preview WHERE peer=? ORDER BY stamp DESC,mid DESC,topic DESC
                              LIMIT ?''', (peer, gc.PREVIEW_TOPICS + len(quoted) + len(excluded))):
        if key in excluded:
            continue
        for mid, body in db.execute('''SELECT mid,body FROM gc_state WHERE peer=? AND topic=? AND safe=1
                                      AND live=1 ORDER BY stamp DESC,mid DESC LIMIT ?''',
                                    (peer, key, len(quoted)+1)):
            if mid not in quoted:
                row = json.loads(body)
                picks.append((gc._when_said(row), key, row))
                break
    picks.sort(reverse=True)
    return [_preview_line(db, peer, key, row, artifacts or ())
            for _, key, row in picks[:gc.PREVIEW_TOPICS]], total


def projection(db, peer):
    result = gc._empty_projection(peer)
    result.update(message_count=count(db, peer), revision_count=count(db, peer, 'edits'),
                  topic_count=count(db, peer, 'topics'), participant_count=count(db, peer, 'people'),
                  topics=topics(db, peer, gc.MAX_MAP_TOPICS, export=True))
    for key, stamp, msgs, edits, partners in db.execute('''SELECT sender,stamp,msgs,edits,partners
            FROM gc_person WHERE peer=? ORDER BY msgs DESC,stamp DESC,sender DESC LIMIT ?''',
            (peer, gc.MAX_MAP_PARTICIPANTS)):
        active = [r[0] for r in db.execute('''SELECT topic FROM gc_pair WHERE peer=? AND sender=?
            ORDER BY firstpos DESC LIMIT ?''', (peer, key, gc.MAX_PARTICIPANT_TOPICS))]
        result['participants'][key] = dict(sender_id=None if key.startswith('name:') else int(key),
            name=(_last(db, peer, 'sender', key, 'name') or 'unknown')[:500], message_count=msgs,
            revision_count=edits, topic_count=partners, topics=active[::-1], last_timestamp=stamp)
    for key, stamp, mid, body in db.execute('''SELECT p.topic,p.stamp,p.mid,s.body FROM gc_preview p
        CROSS JOIN gc_state s ON s.peer=p.peer AND s.topic=p.topic AND s.mid=p.mid WHERE p.peer=?''', (peer,)):
        width = len(_preview_line(db, peer, key, json.loads(body), ()))
        result['queryless_preview_topics'][key] = [stamp, mid, width]
    result['archive_mtime_ns'], result['archive_size'] = gc._archive_signature(peer)[:2]
    return result
