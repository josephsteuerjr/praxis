"""Edition Matrix projections and delivery ledger. No account credentials or implicit sends."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import json
import re
import sqlite3
import time
from urllib.parse import quote
from . import freeze

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(a TEXT PRIMARY KEY, server TEXT, mxid TEXT, device TEXT,
   cursor TEXT, updated REAL, active INTEGER);
CREATE TABLE IF NOT EXISTS rooms(k TEXT PRIMARY KEY,a TEXT,r TEXT,kind TEXT,title TEXT,
   locked INTEGER,seen REAL,UNIQUE(a,r));
CREATE TABLE IF NOT EXISTS events(k TEXT,e TEXT,sender TEXT,stamp INTEGER,kind TEXT,
   body TEXT,target TEXT,reply TEXT,thread TEXT,decision TEXT,PRIMARY KEY(k,e));
CREATE INDEX IF NOT EXISTS targets ON events(k,target);
CREATE TABLE IF NOT EXISTS anchors(k TEXT PRIMARY KEY, last_event TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(a TEXT, id TEXT, k TEXT, tx TEXT UNIQUE, body_hash TEXT,
   run TEXT, generation TEXT, accepted TEXT, PRIMARY KEY(a,id));
"""
KEY = re.compile(r'mx-[0-9a-f]{64}')

# The display database is not authority for a model call or a send. Keep the
# queue, exact input digest, filtered cursor and attempt markers in the runner's
# protected control directory. Attach it to commit ingress and projection together.
PILOT_SCHEMA = '''
CREATE TABLE IF NOT EXISTS pilot.session(id INTEGER PRIMARY KEY CHECK(id=1),
    k TEXT, epoch TEXT, cursor TEXT, verified REAL);
CREATE TABLE IF NOT EXISTS pilot.turns(k TEXT, e TEXT, epoch TEXT, source TEXT,
    state TEXT, answer TEXT DEFAULT '', accepted TEXT DEFAULT '', PRIMARY KEY(k,e));
CREATE INDEX IF NOT EXISTS pilot.admission ON turns(k,epoch,state);
-- Written at the last boundary before PUT. A zero deadline means that the
-- attempt has no proven rejection. Legacy uncertain sends have no such proof.
CREATE TABLE IF NOT EXISTS pilot.attempts(k TEXT, e TEXT, binding TEXT NOT NULL,
    retry_at REAL NOT NULL, PRIMARY KEY(k,e));
'''

@dataclass(frozen=True)
class PilotScope:
    k: str
    epoch: str
    device: str
    senders: frozenset[str]

class DeliveryConflict(ValueError):
    """Local intent or reference cannot authorize the proposed send."""

def pilot_config(tree):
    return Path(tree)/'memory/.control/matrix-pilot.json'

def pilot_path(tree):
    return pilot_config(tree).with_suffix('.sqlite3')

def digest(*parts):
    return sha256(json.dumps(parts,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def room_key(account,room):
    # Room v12+ also has opaque IDs without a server suffix.
    if not isinstance(room,str) or not re.fullmatch(r'!(?:[^\s/]+:[^\s/]+|[A-Za-z0-9_-]{43})',room):
        raise ValueError('Invalid Matrix room')
    return 'mx-'+digest(account,room)

def event_id(value):
    return (isinstance(value,str) and value.startswith('$') and 1<len(value)<=1024
            and value.isprintable() and not any(ch.isspace() for ch in value))

def path(tree):
    return Path(tree)/'memory/.state/matrix-edition.sqlite3'

@contextmanager
def db(tree, *, write=False, pilot=False):
    p=path(tree)
    if write:
        p.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(p if write else p.absolute().as_uri()+'?mode=ro', uri=not write)) as c:
        c.row_factory=sqlite3.Row
        if write:
            c.executescript(SCHEMA)
        if pilot:
            q = pilot_path(tree)
            c.execute('ATTACH DATABASE ? AS pilot', (str(q) if write else q.absolute().as_uri()+'?mode=ro',))
            if write:
                c.executescript(PILOT_SCHEMA)
        with c:
            c.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield c

def register(tree,server,mxid,device):
    """Called only after remote identity and local account authority agree."""
    if not re.fullmatch(r'@[^\s/]+:[^\s/]+',mxid) or not device:
        raise ValueError('Invalid account')
    a=digest(server,mxid)
    with freeze._db(tree,True):
        pass
    with db(tree,write=True) as c:
        c.execute('''INSERT INTO accounts VALUES(?,?,?,?,NULL,0,1)
            ON CONFLICT(a) DO UPDATE SET device=excluded.device,active=1''',(a,server,mxid,device))
    return a

def disconnect(tree,a):
    with db(tree,write=True) as c:
        c.execute('UPDATE accounts SET active=0 WHERE a=?',(a,))

def account(c,a):
    row=c.execute('SELECT * FROM accounts WHERE a=? AND active=1',(a,)).fetchone()
    if not row:
        raise PermissionError('Matrix session unavailable')
    return row

def cursor(tree,a):
    with db(tree) as c:
        return account(c,a)['cursor']

def _cursor(c, me, scope):
    if scope is None:
        return me['cursor']
    if me['device'] != scope.device:
        raise PermissionError('Matrix device changed')
    row=c.execute('SELECT cursor FROM pilot.session WHERE k=? AND epoch=?',
                  (scope.k,scope.epoch)).fetchone()
    return row[0] if row else None

def pilot_cursor(tree, a, scope):
    with db(tree,write=True,pilot=True) as c:
        return _cursor(c,account(c,a),scope)

def source_hash(row):
    return digest(*(row[f] for f in ('k','e','sender','body','thread','stamp')))

def pilot_intent(a,k,e):
    return 'mx-'+digest(a,k,e)

def _transaction(a,ident):
    return 'helene-'+digest(a,ident)[:40]

def _content(body,reply,thread):
    content={'msgtype':'m.text','body':body}
    relation={}
    if reply: relation['m.in_reply_to']={'event_id':reply}
    if thread: relation.update(rel_type='m.thread',event_id=thread)
    if relation: content['m.relates_to']=relation
    return content

def _binding(c,a,scope,row,body):
    """Bind the protected source to precisely one edition transaction and payload."""
    k,e=scope.k,row['e']
    ident=pilot_intent(a,k,e)
    tx=_transaction(a,ident)
    fingerprint=digest(k,ident,_content(body,e,row['thread']))
    if not c.execute('''SELECT 1 FROM outbox WHERE a=? AND k=? AND id=? AND run=?
                        AND tx=? AND body_hash=? AND accepted IS NULL''',
                     (a,k,ident,ident,tx,fingerprint)).fetchone():
        raise DeliveryConflict('Matrix transaction changed')
    return digest(scope.epoch,row['source'],fingerprint)

def mark_attempt(c,a,scope,row,body):
    """In the caller's final guarded transaction, before the first byte of PUT."""
    k,e=scope.k,row['e']
    binding=_binding(c,a,scope,row,body)
    prior=c.execute('SELECT * FROM pilot.attempts WHERE k=? AND e=?',(k,e)).fetchone()
    if prior and (prior['binding']!=binding or not 0 < prior['retry_at'] <= time.time()):
        raise DeliveryConflict('Matrix attempt not retryable')
    if not c.execute("""UPDATE pilot.turns SET state='sending' WHERE k=? AND e=?
                        AND epoch=? AND state='prepared' AND answer=?""",(k,e,scope.epoch,body)).rowcount:
        raise DeliveryConflict('Matrix decision changed')
    c.execute('INSERT OR REPLACE INTO pilot.attempts VALUES(?,?,?,0)',(k,e,binding))

def _accept(c,a,scope,row,body,accepted,state):
    k,e=scope.k,row['e']
    binding=_binding(c,a,scope,row,body)
    attempt=c.execute('SELECT binding FROM pilot.attempts WHERE k=? AND e=? AND retry_at=0',(k,e)).fetchone()
    if not attempt or attempt[0]!=binding:
        raise ValueError('Unbound Matrix receipt')
    if (c.execute('SELECT 1 FROM outbox WHERE a=? AND accepted=?',(a,accepted)).fetchone()
            or c.execute('SELECT 1 FROM events JOIN rooms USING(k) WHERE a=? AND e=?',(a,accepted)).fetchone()):
        raise ValueError('Duplicate Matrix receipt')
    if not c.execute("""UPDATE pilot.turns SET state='accepted',accepted=?,answer=?
                        WHERE k=? AND e=? AND epoch=? AND state=? AND source=?""",
                     (accepted,digest(body),k,e,scope.epoch,state,row['source'])).rowcount:
        raise ValueError('Pilot intent changed')
    c.execute('UPDATE outbox SET accepted=? WHERE a=? AND id=?',(accepted,a,pilot_intent(a,k,e)))
    c.execute('DELETE FROM pilot.attempts WHERE k=? AND e=?',(k,e))

def _recover_echo(c,a,scope,event,reply,thread):
    """A lost response may have a server-side receipt on the original device's sync."""
    unsigned=event.get('unsigned')
    if not isinstance(unsigned,dict) or not event_id(reply):
        return
    tx=_transaction(a,pilot_intent(a,scope.k,reply))
    if unsigned.get('transaction_id')!=tx:
        return
    row=c.execute("""SELECT events.*, t.source FROM pilot.turns t JOIN events USING(k,e)
        WHERE k=? AND e=? AND epoch=? AND state='unknown' AND decision='new'""",
        (scope.k,reply,scope.epoch)).fetchone()
    content=event['content']
    if (not row or row['sender'] not in scope.senders or source_hash(row)!=row['source']
            or thread!=row['thread'] or content!=_content(content['body'],reply,thread)):
        return
    try:
        _accept(c,a,scope,row,content['body'],event['event_id'],'unknown')
    except ValueError:
        # An unrelated echo must not block the room cursor or authorize a retry.
        return

def _fill_gap(a, rid, info, anchor, backfill, guard):
    """Read backwards to the exact last committed event, without a write lock."""
    timeline = info.get("timeline", {})
    token = timeline.get("prev_batch")
    live = timeline.get("events", [])
    if not event_id(anchor) or not backfill or not guard:
        raise ValueError("Matrix timeline gap requires backfill")
    seen = set()
    seen_ids = {row.get("event_id") for row in live}
    older = []
    if anchor in seen_ids:
        before = set()
        for row in live:
            if row.get("event_id") == anchor:
                break
            before.add(row.get("event_id"))
        return dict(info, timeline=dict(timeline, limited=False)), before
    for _ in range(32):
        if not isinstance(token,str) or not token or token in seen:
            raise ValueError("Matrix backfill did not reach the previous event")
        seen.add(token)
        guard()
        result = backfill(a, rid, token, 100)
        guard()
        chunk = result.get("chunk")
        if (not isinstance(chunk, list) or not 0 < len(chunk) <= 100
                or result.get("start",token) != token):
            raise ValueError("Invalid Matrix backfill page")
        for row in chunk:
            eid = row.get("event_id")
            if not event_id(eid) or row.get("room_id",rid) != rid:
                raise ValueError("Invalid Matrix backfill identity")
            if eid == anchor:
                break
            if eid in seen_ids:
                raise ValueError("Duplicate Matrix backfill event")
            seen_ids.add(eid)
            older.append(row)
        else:
            token = result.get("end")
            continue
        break
    else:
        raise ValueError("Matrix backfill page limit")
    merged = dict(info, timeline=dict(timeline, limited=False, events=list(reversed(older))+live))
    return merged, {row["event_id"] for row in older}


def sync_page(tree,a,since,page,*,before_room=None,backfill=None,guard=None,pilot=None):
    """Commit page decisions together. Replayed pages cannot advance an unrelated cursor."""
    nxt=page.get('next_batch')
    if not isinstance(nxt,str) or not nxt:
        raise ValueError('Missing sync cursor')
    filled={}
    snapshot={}
    for rid,info in page.get("rooms",{}).get("join",{}).items():
        if since is None or not info.get("timeline",{}).get("limited"):
            continue
        k=room_key(a,rid)
        with db(tree,write=True,pilot=pilot is not None) as c:
            me=account(c,a)
            current=_cursor(c,me,pilot)
            if current != since:
                if current == nxt:
                    return []
                raise ValueError("Stale sync cursor")
            previous=c.execute("SELECT last_event FROM anchors WHERE k=?",(k,)).fetchone()
            snapshot[k]=(me["device"],freeze.generation(tree,k))
        filled[k]=_fill_gap(a,rid,info,previous[0] if previous else None,backfill,guard)
    if filled:
        guard()
    with db(tree,write=True,pilot=pilot is not None) as c:
        me=account(c,a)
        current=_cursor(c,me,pilot)
        if current != since:
            if current==nxt:
                return []
            raise ValueError('Stale sync cursor')
        ready=[]
        for membership in ('invite','join','leave'):
            for rid,info in page.get('rooms',{}).get(membership,{}).items():
                k=room_key(a,rid)
                if pilot is not None and (k!=pilot.k or membership!='join'):
                    raise PermissionError('Outside the Matrix pilot')
                history_ids=set()
                if membership=="join" and k in filled:
                    if snapshot[k][0]!=me["device"]:
                        raise PermissionError("Matrix device changed during backfill")
                    info,history_ids=filled[k]
                if before_room: before_room(k)
                state=info.get('state',info.get('invite_state',{})).get('events',[])
                timeline=info.get('timeline',{})
                if timeline.get('limited') and since is not None:
                    raise ValueError('Matrix timeline gap requires backfill')
                events=timeline.get('events',[])
                old=c.execute('SELECT * FROM rooms WHERE k=?',(k,)).fetchone()
                title=old['title'] if old else rid
                locked=bool(old and old['locked'])
                for item in [*state,*events]:
                    if item.get('type') in ('m.room.encryption','m.room.encrypted'):
                        locked=True
                    if item.get('type')=='m.room.name' and not freeze.blocked(tree,k):
                        title=str(item.get('content',{}).get('name') or rid)[:256]
                c.execute('INSERT OR REPLACE INTO rooms VALUES(?,?,?,?,?,?,?)',
                    (k,a,rid,membership,title,locked,time.time()))
                for row in events:
                    eid=row.get('event_id')
                    if not event_id(eid) or row.get("room_id",rid)!=rid:
                        raise ValueError('Invalid event ID')
                    existing=c.execute('SELECT decision FROM events WHERE k=? AND e=?',(k,eid)).fetchone()
                    if existing:
                        if existing[0]=='sent' and row.get('sender')==me['mxid'] and row.get('type')=='m.room.message':
                            # Replace the local receipt time with server time. Do not
                            # restore text suppressed by a prior redaction or freeze.
                            if (row.get('content') or {}).get('body') is None:
                                c.execute("UPDATE events SET body='',decision='revoked' WHERE k=? AND e=?",(k,eid))
                            elif type(row.get('origin_server_ts')) is int:
                                c.execute("UPDATE events SET stamp=?,decision='echo' WHERE k=? AND e=?",
                                          (row['origin_server_ts'],k,eid))
                        continue
                    content=row.get('content') or {}
                    rel=content.get('m.relates_to',{}) if isinstance(content,dict) else None
                    sender=str(row.get('sender') or '')
                    stamp=int(row.get('origin_server_ts') or 0)
                    kind=row.get('type')
                    target=reply=thread=body=''
                    decision='state'
                    blocked=freeze.blocked(tree,k,when=stamp/1000,mid=eid,
                                           generation=snapshot[k][1] if k in snapshot else None)
                    if kind=='m.room.redaction':
                        target=content.get('redacts') or row.get('redacts') or ''
                        if event_id(target):
                            c.execute("UPDATE events SET body='',decision='revoked' WHERE k=? AND (e=? OR target=?)",
                                      (k,target,target))
                            decision='redaction'
                    elif (blocked or membership!='join' or (pilot is not None
                            and sender!=me['mxid'] and sender not in pilot.senders)):
                        decision='skipped'
                    elif kind=='m.room.encrypted' or (locked and kind=='m.room.message'):
                        decision='needs_keys'
                    elif kind=='m.room.message' and (not isinstance(rel,dict)
                            or not isinstance(rel.get('m.in_reply_to',{}),dict)
                            or ('m.in_reply_to' in rel and not event_id(rel['m.in_reply_to'].get('event_id')))
                            or (rel.get('rel_type') in ('m.thread','m.replace')
                                and not event_id(rel.get('event_id')))):
                        # An invalid thread must never silently become a main-room reply.
                        decision='unsupported'
                    elif kind=='m.room.message' and sender.startswith('@'):
                        reply=(rel.get('m.in_reply_to') or {}).get('event_id','')
                        if rel.get('rel_type')=='m.thread':
                            thread=rel.get('event_id','')
                        if rel.get('rel_type')=='m.replace':
                            target=rel.get('event_id','')
                            content=content.get('m.new_content') or {}
                            decision='edit'
                        else:
                            decision='echo' if sender==me['mxid'] else ('history' if since is None or eid in history_ids else 'new')
                        if c.execute("SELECT 1 FROM events WHERE k=? AND kind='m.room.redaction' AND target IN (?,?)",
                                     (k,eid,target or eid)).fetchone():
                            decision='revoked'
                        elif (isinstance(content,dict) and content.get('msgtype')=='m.text'
                              and isinstance(content.get('body'),str)):
                            body=content['body']
                        else:
                            decision='unsupported'
                    if decision=='skipped':
                        sender=''
                    if pilot is not None and decision=='echo':
                        _recover_echo(c,a,pilot,row,reply,thread)
                    c.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (k,eid,sender,stamp,kind,body,target,reply,thread,decision))
                    if decision=='new': ready.append((k,eid))
                if membership=="join" and events:
                    c.execute("INSERT OR REPLACE INTO anchors VALUES(?,?)",(k,events[-1]["event_id"]))
                elif membership=="leave":
                    c.execute("DELETE FROM anchors WHERE k=?",(k,))
        if pilot is None:
            c.execute('UPDATE accounts SET cursor=?,updated=? WHERE a=?',(nxt,time.time(),a))
        else:
            guard()
            now=time.time()
            c.execute("""UPDATE pilot.turns SET state='held',answer='' WHERE (k!=? OR epoch!=?)
                        AND state IN ('queued','thinking','prepared')""",(pilot.k,pilot.epoch))
            c.execute('UPDATE accounts SET updated=? WHERE a=?',(now,a))
            c.execute('INSERT OR REPLACE INTO pilot.session VALUES(1,?,?,?,?)',
                      (pilot.k,pilot.epoch,nxt,now))
            for k,e in ready:
                row=c.execute("SELECT * FROM events WHERE k=? AND e=? AND decision='new'",(k,e)).fetchone()
                if row and row['sender'] in pilot.senders and row['body'].strip():
                    c.execute('INSERT OR IGNORE INTO pilot.turns(k,e,epoch,source,state) VALUES(?,?,?,?,?)',
                              (k,e,pilot.epoch,source_hash(row),'queued'))
        # Never schedule the model here. Admission is the runner's responsibility.
        return [(k,e) for k,e in ready if c.execute(
            "SELECT 1 FROM events WHERE k=? AND e=? AND decision='new'",(k,e)).fetchone()
            and not freeze.blocked(tree,k)]

def status(tree):
    rows=[]
    if tree and path(tree).is_file():
        with db(tree) as c:
            rows=[dict(r) for r in c.execute("SELECT server,mxid,device,updated FROM accounts WHERE active")]
    result=dict(accounts=rows, mode="local_history", login=False, e2ee=False, writable=False)
    if tree and pilot_path(tree).is_file():
        with closing(sqlite3.connect(pilot_path(tree).absolute().as_uri()+'?mode=ro', uri=True)) as c:
            row=c.execute('SELECT verified FROM session').fetchone()
            result['held']=c.execute("SELECT COUNT(*) FROM turns WHERE state IN ('held','unknown')").fetchone()[0]
            if row and pilot_config(tree).is_file():
                result.update(mode='pilot',recent=0<=time.time()-row[0]<60)
    return result

def chats(tree):
    if not tree or not path(tree).is_file():
        return []
    with db(tree) as c:
        return [dict(peer_id=r['k'],kind='matrix',title=r['title']+' · '+r['mxid']+' · '+r['r'],
                     membership=r['kind'],needs_keys=bool(r['locked']),messages=r['n'],mtime_ns=int(r['seen']*1e9))
                for r in c.execute("""SELECT rooms.*,mxid,(SELECT COUNT(*) FROM events e WHERE e.k=rooms.k
                    AND decision IN ('new','history','echo','sent')) n FROM rooms JOIN accounts USING(a)
                    WHERE active AND kind!='leave' ORDER BY seen DESC""")]

def history(tree,k,n=200):
    if not tree or not path(tree).is_file():
        return []
    with db(tree) as c:
        rows=c.execute("""SELECT e.* FROM events e JOIN rooms r USING(k) JOIN accounts USING(a)
            WHERE active AND r.kind='join' AND e.k=? AND decision IN ('history','echo','sent','new')
            ORDER BY stamp DESC,e.e DESC LIMIT ?""",(k,max(1,min(n,600)))).fetchall()
        out=[]
        for row in reversed(rows):
            edit=c.execute("""SELECT body FROM events WHERE k=? AND target=? AND sender=? AND decision='edit'
                             ORDER BY stamp DESC,e DESC LIMIT 1""",(k,row['e'],row['sender'])).fetchone()
            out.append(dict(timestamp=datetime.fromtimestamp(row['stamp']/1000,timezone.utc).isoformat(),
                            outgoing=row['decision'] in ('echo','sent'),sender_name=row['sender'],
                            text=edit[0] if edit else row['body'],message_id=row['e'],
                            reply_to=row['reply'],thread=row['thread'],edited=bool(edit)))
        return out

def deliver(tree,a,rid,ident,run,body,*,reply='',thread='',transport,guard,pilot=False):
    """Same intent, transaction and remote receipt on retry. Transport is account-bound."""
    k=room_key(a,rid)
    if pilot and (not isinstance(pilot,PilotScope) or pilot.k!=k or not event_id(reply)
                  or ident!=run or ident!=pilot_intent(a,k,reply)):
        raise DeliveryConflict('Invalid Matrix intent')
    if not ident or not run or not isinstance(body,str) or not body.strip():
        raise DeliveryConflict('Missing identity or text')
    content=_content(body,reply,thread)
    fingerprint=digest(k,run,content)
    tx=_transaction(a,ident)
    generation=freeze.generation(tree,k)
    with db(tree,write=True) as c:
        me=account(c,a)
        old=c.execute('SELECT * FROM outbox WHERE a=? AND id=?',(a,ident)).fetchone()
        if old:
            if (old['body_hash']!=fingerprint or old['tx']!=tx or old['run']!=run or old['k']!=k):
                raise DeliveryConflict('Delivery identity conflict')
            if event_id(old['accepted']):
                if pilot: raise DeliveryConflict('Matrix pilot intent already used')
                return old['accepted']
            if old['generation']!=json.dumps([me['device'],generation]):
                raise PermissionError('Delivery generation changed')
        room=c.execute('SELECT * FROM rooms WHERE k=? AND a=?',(k,a)).fetchone()
        if not room or room['kind']!='join' or room['locked'] or freeze.blocked(tree,k):
            raise PermissionError('Room unavailable or needs keys')
        for ref in (reply,thread):
            if ref and not c.execute("SELECT 1 FROM events WHERE k=? AND e=? AND decision IN ('new','history','echo','sent')",
                                     (k,ref)).fetchone():
                raise DeliveryConflict('Unknown reply source')
        if not old:
            c.execute('INSERT INTO outbox VALUES(?,?,?,?,?,?,?,NULL)',
                      (a,ident,k,tx,fingerprint,run,json.dumps([me['device'],generation])))
    guard()
    if freeze.blocked(tree,k,generation=generation): raise PermissionError('Room changed')
    if transport.encryption(a,rid) is not False:
        raise PermissionError('Encryption state unknown or needs keys')
    guard()
    with db(tree) as c:
        if account(c,a)['device']!=me['device'] or not c.execute(
                "SELECT 1 FROM rooms WHERE k=? AND kind='join' AND NOT locked",(k,)).fetchone():
            raise PermissionError('Matrix session changed')
    if freeze.blocked(tree,k,generation=generation): raise PermissionError('Room changed')
    if pilot:
        guard()
    result=transport.put(a,'/_matrix/client/v3/rooms/'+quote(rid,safe='')+'/send/m.room.message/'+tx,content)
    accepted=result.get('event_id')
    if not event_id(accepted) or accepted in (reply,thread) or 'errcode' in result:
        raise ValueError('Missing delivery receipt')
    with db(tree,write=True,pilot=bool(pilot)) as c:
        if pilot:
            row=c.execute("""SELECT events.*, t.source FROM pilot.turns t JOIN events USING(k,e)
                            WHERE k=? AND e=? AND epoch=? AND state='sending' AND answer=?""",
                          (k,reply,pilot.epoch,body)).fetchone()
            if not row or source_hash(row)!=row['source'] or row['thread']!=thread or pilot.k!=k:
                raise ValueError('Pilot intent changed')
            _accept(c,a,pilot,row,body,accepted,'sending')
            # A successful PUT is already a receipt. Do not lose the answer
            # from the next turn's history if /sync lags or the runner restarts.
            if (not freeze.blocked(tree,k,generation=generation) and not c.execute(
                    "SELECT 1 FROM events WHERE k=? AND kind='m.room.redaction' AND target=?",
                    (k,accepted)).fetchone()):
                c.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)',
                          (k,accepted,me['mxid'],int(time.time()*1000),'m.room.message',body,'',reply,thread,'sent'))
        elif not c.execute('UPDATE outbox SET accepted=? WHERE a=? AND id=? AND (accepted IS NULL OR accepted=?)',
                         (accepted,a,ident,accepted)).rowcount:
            raise ValueError('Remote receipt conflict')
    return accepted
