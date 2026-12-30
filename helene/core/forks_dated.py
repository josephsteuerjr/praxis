"""Explicit one-time conversion of a *staged* legacy file tree, never a live repair.

No rewriting history, no wakes. Decisions needed by pre-Forks binaries must be
expressed as dated Life evidence. The small private manifest only distinguishes
specific old deletion spellings from interrupted NEW writes and records
which redundant per-topic tombstones the old reader will still display.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from itertools import groupby
import hashlib
import json

from core.file_state import replace_text
import forks_archive as ar
import forks_runtime as runtime
import group_context as gc
import memory_life as life
import memory_provenance as proof


NAME = 'forks.dated.json'
SCHEMA = 'praxis.forks.dated.v4'
RETIRED = 2  # redundant deletion, never replay as speech


class UnpairedEdits(RuntimeError):
    """Public refusal carries only a count; the inventory is a private read."""

    def __init__(self, count):
        self.count = count
        super().__init__(f'dated migration: unpaired live edits require review: {count}')


def review_unpaired(db):
    """List physical receipts on a frozen, fully imported cut, not replay grants.

    A covered winner or one in another topic still wins for the entire peer.
    An absent winner doesn't tell us why it is missing. Never infer a cause,
    reconstruct conversation text or discard a suspect receipt on that basis.
    """
    rows = db.execute('''SELECT a.peer,a.offset,a.end,a.sha256,a.mid,a.topic,
                                json_extract(a.body,'$.edited_at')
                         FROM archive_receipt a
                         WHERE a.pending=1 AND a.revision=1
                           AND json_extract(a.body,'$.origin')='live'
                           AND json_extract(a.body,'$.kind')='message'
                           AND NOT EXISTS (SELECT 1 FROM ev e INDEXED BY ev_winner
                                           WHERE e.peer=a.peer AND e.mid=a.mid
                                             AND e.mid IS NOT NULL AND e.current=1)
                         ORDER BY a.peer,a.offset''')
    return [dict(peer=peer, offset=offset, end=end, sha256=digest, mid=mid,
                 chat=ar._chat(peer, {'topic_id': topic}), topic=topic, edited_at=stamp,
                 reason='no_elected_life', cause='unknown')
            for peer, offset, end, digest, mid, topic, stamp in rows]


def _require(ok, reason):
    if not ok:
        raise RuntimeError('dated migration: ' + reason)


def _pin(raw):
    return b'dated-v4:' + hashlib.sha256(raw).hexdigest().encode() + b'\n'


def receipt(root):
    path = root / '.state' / NAME
    lease = root / '.state' / 'forks.service'
    pin = lease.read_bytes() if lease.exists() else b''
    if pin in (b'', b'enrolled\n') and not path.exists():
        return None
    raw = path.read_bytes()
    _require(pin == _pin(raw), 'receipt changed or incomplete staging')
    data = json.loads(raw, object_pairs_hook=runtime.unique)
    _require(data['schema'] == SCHEMA, 'unknown receipt')
    return data


def file_receipt(root):
    """The file reader has no SQL archive cut to check its retained receipt."""
    import forks_service
    if forks_service._mode(root) != 'legacy':
        return {}
    data = receipt(root)
    state = root / '.state'
    try:
        seal = json.loads((state / 'forks.archive-only.json').read_bytes(), object_pairs_hook=runtime.unique)
    except FileNotFoundError:
        _require(data is None and not (state / 'forks.epoch').exists(), 'missing file return seal')
        return {}
    expected = hashlib.sha256((state / NAME).read_bytes()).hexdigest() if data else None
    _require(isinstance(seal, dict) and seal.get(':dated:') == expected, 'incomplete file return')
    return data or {}


def legacy_edits(peer):
    """Load only the evidence pinned for this group, even without a projection."""
    data = file_receipt(life.MEM_DIR)
    for room, start, end, digest in data.get('unconfirmed', ()):
        if room != str(peer):
            continue
        with gc.archive_path(room).open('rb') as stream:
            stream.seek(start)
            raw = stream.read(end-start)
        _require(hashlib.sha256(raw).hexdigest() == digest, 'changed legacy archive evidence')
        yield json.loads(raw, object_pairs_hook=runtime.unique)


def legacy_pin(peer, mid, edit_source=None):
    """Rollback to file storage in this release, without re-admitting a pin."""
    return any(row['message_id'] == mid and (edit_source is None or gc.epoch_life_signature(row)[0] == edit_source)
               for row in legacy_edits(peer))


def _mirror(row, winner):
    return (proof.telegram_revision_kind(row) == proof.telegram_revision_kind(winner) == 'delete'
            and ar._signature(row) == ar._signature(winner) and row['actor'] == winner['actor']
            and row['direction'] == 'in' and row['actor'] == 'Telegram')


def mirrors(store, data):
    result = set()
    for eid, digest in data['mirrors'] if data else ():
        row = store.db.execute('SELECT body,digest FROM ev JOIN locator USING(id) WHERE id=?', (eid,)).fetchone()
        _require(row and row[1] == digest, 'changed topic deletion')
        event = json.loads(row[0])
        winner, _, place = ar._winner(store.db, proof.telegram_message_key(event))
        _require(winner and _mirror(event, winner) and store.resolve(event['chat_id']) != place,
                 'not an identical deletion in another place')
        result.add(eid)
    return result


def restore(store):
    """Reapply only pinned exceptional addresses, including on a SQL rebuild."""
    data = receipt(store.root)
    if not data:
        return
    mirrors(store, data)
    db = store.db
    for eid, locator in data['sources'].items():
        row = db.execute('SELECT day,offset,size,digest FROM locator WHERE id=?', (eid,)).fetchone()
        _require(row and list(row) == locator, 'missing or changed Life evidence')
    for peer, offset, digest in data['edits']:
        row = db.execute('SELECT sha256 FROM archive_receipt WHERE peer=? AND offset=?',
                         (peer,offset)).fetchone()
        _require(row and row[0] == digest, 'missing or changed archive evidence')
    for peer, offset, digest in data['early']:
        row = db.execute('SELECT sha256,revision FROM archive_receipt WHERE peer=? AND offset=?',
                         (peer,offset)).fetchone()
        _require(row and row[0] == digest and row[1] in (1,3), 'changed early edit')
        if row[1] != 3:
            db.execute('UPDATE archive_receipt SET revision=3,pending=0,joined=NULL WHERE peer=? AND offset=?',
                       (peer,offset))
    held = data.get('unconfirmed', [])
    for peer, offset, end, digest in held:
        row = db.execute('SELECT end,sha256,revision,body FROM archive_receipt WHERE peer=? AND offset=?',
                         (peer, offset)).fetchone()
        _require(row and row[:2] == (end, digest) and row[2] in (1, 4), 'changed unconfirmed edit')
        raw = json.loads(row[3])
        _require(raw['kind'] == 'message' and raw.get('origin') == 'live' and ar.is_revision(raw),
                 'not an archived edit')
        db.execute('UPDATE archive_receipt SET pending=0 WHERE peer=? AND mid=? AND revision=0 AND pending=1',
                   (peer, raw['message_id']))
        if row[2] != 4:
            db.execute('UPDATE archive_receipt SET revision=4,pending=0,joined=NULL WHERE peer=? AND offset=?',
                       (peer, offset))
        # Backfill may have redelivered the exact payload under another
        # origin, including before pins were restored during a rebuild.
        for other, body in db.execute('SELECT offset,body FROM archive_receipt WHERE peer=? AND mid=? '
                "AND revision=1 AND pending=1 AND json_extract(body,'$.origin')='backfill'",
                (peer, raw['message_id'])).fetchall():
            if gc.epoch_life_signature(json.loads(body))[0] == gc.epoch_life_signature(raw)[0]:
                db.execute('UPDATE archive_receipt SET pending=0 WHERE peer=? AND offset=?', (peer,other))
    _require(db.execute('SELECT count(*) FROM archive_receipt WHERE revision=4 AND pending=0 '
                        'AND joined IS NULL').fetchone()[0] == len(held) == db.execute(
                            'SELECT count(*) FROM archive_receipt WHERE revision=4').fetchone()[0],
             'unlisted or active disputed edits')
    for peer, offset, end, digest, reason in data['archive']:
        row = db.execute('SELECT end,sha256,body,mid,pending,revision FROM archive_receipt '
                         'WHERE peer=? AND offset=?', (peer,offset)).fetchone()
        _require(row and row[:2] == (end,digest) and row['revision'] in (1, RETIRED),
                 'changed historic archive receipt')
        winner, _, _ = ar._winner(db, (peer, row['mid']))
        _require(reason == 'deleted' and winner and proof.telegram_revision_kind(winner) == 'delete',
                 'deletion lost')
        if row['revision'] != RETIRED or row['pending']:
            db.execute('UPDATE archive_receipt SET revision=?,pending=0,joined=NULL WHERE peer=? AND offset=?',
                       (RETIRED,peer,offset))
    _require(db.execute('SELECT count(*) FROM archive_receipt WHERE revision=?', (RETIRED,)).fetchone()[0]
             == len(data['archive']), 'unlisted archive exceptions')


def _elections(store, data):
    db = store.db
    rows = db.execute('SELECT place,peer,mid,body,current FROM ev WHERE mid IS NOT NULL ORDER BY place,peer,mid,ts,id')
    for _, group in groupby(rows, lambda r: r[:3]):
        versions = [(json.loads(r['body']),r['current']) for r in group]
        if len(versions) == 1 and versions[0][1]:
            continue
        local, = proof.current_conversation_events(r for r,_ in versions)
        key = proof.telegram_message_key(local)
        winner, _, place = ar._winner(db,key)
        _require(winner is not None, 'no elected Life version')
        if winner['id'] == local['id']:
            continue
        if place != store.resolve(local['chat_id']):
            _require(_mirror(local,winner), 'unrelated topic winners')
            digest, = db.execute('SELECT digest FROM locator WHERE id=?',(local['id'],)).fetchone()
            data['mirrors'].append([local['id'], digest])
            continue
        _require(proof._revision_rank(local) == proof._revision_rank(winner)
                 and proof.telegram_revision_kind(local) == 'edit'
                 and local['direction'] == winner['direction'] == 'in'
                 and local['actor'] == winner['actor'], 'unresolved equal-date identity')
        yield key, local, winner


def check_deletions(db, promoting=(), *, recovering=False, planned=None):
    """Offline only. Even unstamped archive tombstones exclude current speech."""
    for peer, mid in db.execute("SELECT DISTINCT peer,mid FROM archive_receipt "
                                "WHERE json_extract(body,'$.kind')='deletion'"):
        key = peer, mid
        winner, _, _ = ar._winner(db, key)
        if recovering and db.execute("SELECT 1 FROM archive_receipt INDEXED BY archive_pending_mid WHERE peer=? AND mid=? AND pending=1 "
                                     "AND revision=1 AND json_extract(body,'$.origin')='live' "
                                     "AND json_extract(body,'$.kind')='deletion' LIMIT 1", key).fetchone():
            # Same active reader, not a cutover: its ordinary cut_guard still
            # owes an exact replay. Never synthesize a receipt during rebuild.
            continue
        # A delayed live edit cannot supersede an elected tombstone. Like
        # other revisions it must go through replay, never the original queue.
        _require(not db.execute("SELECT 1 FROM archive_receipt INDEXED BY archive_pending_mid WHERE peer=? AND mid=? AND pending=1 "
                                "AND json_extract(body,'$.kind')='message' "
                                "AND NOT (? AND revision=1 AND json_extract(body,'$.origin') IS 'live') LIMIT 1",
                                (*key, recovering and winner is not None and
                                 proof.telegram_revision_kind(winner) == 'delete')).fetchone(),
                 'archive deletion conflicts with pending message')
        _require(key not in promoting, 'archive deletion conflicts with edit')
        if winner and proof.telegram_revision_kind(winner) != 'delete':
            _require(planned is not None, 'archive deletion conflicts with Life')
            planned.append((key, winner))


def _plan(store, *, preserve=False):
    data = dict(schema=SCHEMA, archive=[], mirrors=[], added=[], sources={}, edits=[], early=[])
    if preserve:
        data['unconfirmed'] = []
    db = store.db
    for peer, offset, digest, body, mid in db.execute(
            'SELECT peer,offset,sha256,body,mid FROM archive_receipt WHERE revision=3'):
        sid = gc.epoch_life_signature(json.loads(body))[0]
        eid, = db.execute("SELECT id FROM ev WHERE peer=? AND mid=? AND json_extract(body,'$.source_id')=?",
                          (peer,mid,sid)).fetchone()
        data['sources'][eid] = list(db.execute('SELECT day,offset,size,digest FROM locator WHERE id=?',(eid,)).fetchone())
        data['early'].append([peer,offset,digest])
    ties = {key:(local,winner) for key,local,winner in _elections(store,data)}
    edits = defaultdict(list)
    counts = Counter(mirrors=len(data['mirrors']))
    for peer,offset,end,digest,body,mid in store.db.execute(
            'SELECT peer,offset,end,sha256,body,mid FROM archive_receipt WHERE revision=1 AND pending=1'):
        raw = json.loads(body)
        key = peer,mid
        winner, _, place = ar._winner(store.db,key)
        _require(raw.get('origin') == 'live', 'not a live archive receipt')
        if raw['kind'] == 'deletion':
            _require(winner and proof.telegram_revision_kind(winner) == 'delete', 'unproved deletion')
            reason = 'deleted'
        else:
            signature = gc.epoch_life_signature(raw)
            pure = gc.epoch_life_signature({k:v for k,v in raw.items() if k != 'life_source'})
            if 'life_source' in raw:
                _require(pure and raw['life_source'] == dict(zip(('source_id','direction','line'),pure)),
                         'invalid historical stamp')
            if preserve:
                # A winner for this number is not a receipt for this revision.
                # Never give the old archive a replay grant, even on rebuild.
                _require(signature and signature == pure and signature[1] == 'in' and not raw.get('outgoing')
                         and raw.get('sender_name') and raw.get('edited_at')
                         and (not winner or (winner['direction'] == 'in' and
                              store.resolve(ar._chat(peer, raw)) == place)), 'unproved edit or foreign place')
                data['unconfirmed'].append([peer,offset,end,digest])
                if winner:
                    data['sources'][winner['id']] = list(db.execute(
                        'SELECT day,offset,size,digest FROM locator WHERE id=?',(winner['id'],)).fetchone())
                counts['unconfirmed'] += 1
                continue
            _require(signature and signature == pure and signature[1] == 'in' and not raw.get('outgoing')
                     and raw.get('sender_name') and winner and winner['direction'] == 'in'
                     and store.resolve(ar._chat(peer,raw)) == place, 'unproved edit or foreign place')
            order = int(raw.get('revision_order') or 0)
            rank = proof._rank_fields('edit',raw['edited_at'],order,None)
            _require(rank[1] > 0 and rank[1] > proof._revision_rank(winner)[1][1]
                     and proof.telegram_revision_kind(winner) != 'delete', 'not a strictly later edit')
            _require(not store.db.execute('SELECT 1 FROM ev WHERE peer=? AND mid=? '
                     "AND json_extract(body,'$.source_id')=?", (*key, signature[0])).fetchone(),
                     'conflicting edit identity')
            data['edits'].append([peer,offset,digest])
            edits[key].append((rank, raw, signature, digest, winner))
            continue
        counts[reason] += 1
        data['archive'].append([peer,offset,end,digest,reason])
    additions = []
    for key, versions in edits.items():
        ties.pop(key, None)
        _require(len({item[0] for item in versions}) == len(versions), 'ambiguous archive dates')
        _require(len({ar._chat(key[0],v[1]) for v in versions}) == 1, 'conflicting archive routes')
        for rank, raw, (sid, direction, line), digest, old in sorted(versions, key=lambda item:item[0]):
            target = dict(chat_id=ar._chat(key[0],raw), id=old['id'])
            additions.append((key,target,sid,line,raw['sender_name'],rank,'archive',digest))
    for key,(local,old) in ties.items():
        additions.append((key, local, local['source_id'], local['text'], local['actor'],
                          proof._revision_rank(local)[1], 'tie', old['id']))
    withdrawn = []
    check_deletions(db, edits.keys() | ties.keys(), planned=withdrawn)
    for key, old in withdrawn:
        # Telegram deletions identify the peer and message, not a topic.
        # Withdraw only at the established Life address. Do not import sender,
        # reply or topic metadata from the archive into that conversation.
        peer, mid = key
        rows = db.execute("SELECT offset,sha256,body FROM archive_receipt INDEXED BY archive_mid WHERE peer=? AND mid=? "
                          "AND json_extract(body,'$.kind')='deletion' LIMIT 2", key).fetchall()
        _require(len(rows) == 1, 'ambiguous archive deletion')
        offset, digest, body = rows[0]
        raw = json.loads(body)
        rank = proof._rank_fields('delete', raw['deleted_at'], 0, None)
        _require(raw.get('origin', '') == '' and 'life_source' not in raw
                 and raw['deleted_at'].endswith(('Z', '+00:00')) and rank[1] > 0
                 and rank[1] >= proof._revision_rank(old)[1][1]
                 and old['direction'] == 'in' and old['source'] == 'telegram'
                 and peer.startswith('-') and peer[1:].isdecimal()
                 and (old['meta'].get('is_dm') is False or old['meta'].get('is_dm') is None),
                 'unproved archive deletion')
        sid, _, line = gc.epoch_life_signature(dict(kind='deletion',message_id=mid))
        data['edits'].append([peer,offset,digest])  # pin the exact input, including its address
        additions.append((key,old,sid,line,'Telegram',rank,'withdrawal',digest))
    return data, counts, additions


def migrate(store, lease, *, preserve=False):
    """On a fresh offline staging tree only. Discard the stage on ANY failure."""
    import os
    _require(not os.fstat(lease.fileno()).st_size and receipt(store.root) is None, 'already enrolled')
    unpaired = review_unpaired(store.db)
    if unpaired and not preserve:
        # Keep a conflicting tombstone visible as a deletion failure even
        # when an edit on the same key also has no elected Life version.
        check_deletions(store.db, planned=[])
        raise UnpairedEdits(len(unpaired))
    data, counts, additions = _plan(store, preserve=preserve)
    with runtime.activate(store):
        for key, old, sid, line, actor, rank, reason, evidence in additions:
            # This is the time of this observation, not an inferred historical
            # observation. Keep the original Telegram time and update order.
            now = life._utc_iso()
            _require(life._epoch(now) > rank[-1], 'cannot resolve a future observation')
            chat = old['chat_id']
            row = life.append_event('conversation_message', chat_id=chat, actor=actor, direction='in',
                text=line, source='telegram', source_id=sid, ts=rank[1],
                dedupe_key=f'telegram:{chat}:{sid}:in',
                meta=dict(is_dm=old['meta'].get('is_dm') if reason == 'tie' else False,
                          time_quality='historical', observed_at=now, revision_order=rank[3],
                          forks_conversion=dict(reason=reason, prior=old['id'], evidence=evidence)))
            current, _, _ = ar._winner(store.db,key)
            _require(current == row and row['text'] == line, 'historical winner not confirmed')
            counts[reason] += 1
            data['added'].append(row['id'])
            for eid in [row['id'],old['id']] + ([evidence] if reason == 'tie' else []):
                data['sources'][eid] = list(store.db.execute(
                    'SELECT day,offset,size,digest FROM locator WHERE id=?', (eid,)).fetchone())
    check_deletions(store.db)
    path = store.root / '.state' / NAME
    raw = json.dumps(data, sort_keys=True, separators=(',',':')) + '\n'
    replace_text(path, raw)
    lease.write(_pin(raw.encode()))
    lease.flush()
    os.fsync(lease.fileno())
    with store.transaction():
        store.db.execute("UPDATE control SET status='loading'")
        restore(store)
        store._ready()
    return dict(counts)
