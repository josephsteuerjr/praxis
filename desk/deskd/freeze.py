"""Per-tree room policy. Cursor and revision rows never contain message bodies."""
from contextlib import contextmanager, closing
from pathlib import Path
import re
import sqlite3
import time
import uuid

LOCAL = re.compile(r"window(?:-[0-9a-f]{8})?")
TG = re.compile(r"-?[1-9][0-9]{0,19}(?:__topic__[1-9][0-9]{0,19})?")
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policy(k TEXT PRIMARY KEY, rev INTEGER, frozen INTEGER, cutoff REAL);
CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, k TEXT, rev INTEGER, desired INTEGER);
CREATE TABLE IF NOT EXISTS skipped(k TEXT, mid TEXT, PRIMARY KEY(k, mid));
"""

def _path(tree):
    return Path(tree) / "memory/.control/room-policy.sqlite3"

@contextmanager
def _db(tree, write=False):
    p = _path(tree)
    p.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(p, timeout=5)) as db:
        with db:
            if write:
                db.executescript(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR IGNORE INTO meta VALUES('tree',?)", (uuid.uuid4().hex,))
            else:
                db.execute("BEGIN")
            yield db

def bind(tree, account):
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(account)):
        raise ValueError("Telegram account unavailable")
    with _db(tree, True) as db:
        db.execute("INSERT OR REPLACE INTO meta VALUES('telegram',?)", (str(account),))

def _identity(db, room, account=None):
    if not isinstance(room, str):
        raise ValueError("Invalid room")
    if room in ('pult',''):
        room = 'window'
    meta = dict(db.execute("SELECT k,v FROM meta"))
    if LOCAL.fullmatch(room):
        return meta["tree"]+"/local/owner/"+room
    if re.fullmatch(r"mx-[0-9a-f]{64}", room):
        # The digest binds the confirmed homeserver + MXID and exact room_id.
        return meta["tree"]+"/matrix/"+room
    if TG.fullmatch(room):
        who = meta.get("telegram")
        if not who or (account and str(account)!=who):
            raise ValueError("Telegram account unavailable or changed")
        return meta["tree"]+"/telegram/"+who+"/"+room
    raise ValueError("Invalid room")

def _read(db, k):
    rev, frozen, cutoff = db.execute("SELECT rev,frozen,cutoff FROM policy WHERE k=?", (k,)).fetchone() or (0,0,0)
    pending = db.execute("SELECT v FROM meta WHERE k=?", ("thaw:"+k,)).fetchone()
    return dict(key=k, rev=rev, frozen=bool(frozen), cutoff=cutoff, syncing=bool(pending))


def pending(tree, account):
    """Snapshot only this Telegram identity before polling. No queue mutation."""
    if not tree or not account or not _path(tree).is_file():
        return ()
    with _db(tree) as db:
        meta = dict(db.execute("SELECT k,v FROM meta"))
        if meta.get("telegram") != str(account):
            return ()
        prefix = "thaw:"+meta["tree"]+"/telegram/"+str(account)+"/"
        return tuple((k[5:],int(v)) for k,v in meta.items() if k.startswith(prefix))


def finish(tree, account, snapshot, *, high=None):
    """Accept an empty Bot API poll or a per-peer MTProto high-water mark."""
    if high is not None and (type(high) is not int or high < 0 or len(snapshot) != 1):
        raise ValueError("Invalid Telegram cursor")
    with _db(tree, True) as db:
        meta = dict(db.execute("SELECT k,v FROM meta"))
        if meta.get("telegram") != str(account):
            return False
        prefix = meta["tree"]+"/telegram/"+str(account)+"/"
        accepted = False
        for k,rev in snapshot:
            if not k.startswith(prefix) or meta.get("thaw:"+k) != str(rev):
                continue
            if high is not None:
                db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                           ("high:"+k,str(max(high,int(meta.get("high:"+k,0))))))
            db.execute("DELETE FROM meta WHERE k=?", ("thaw:"+k,))
            accepted = True
        return accepted

def state(tree, room, command=None):
    with _db(tree, True) as db:
        k = _identity(db, room)
        now = _read(db, k)
        if command is None:
            return dict(now, ok=True)
        desired, rev, rid = (command.get(n) for n in ('frozen','rev','id'))
        if (type(desired) is not bool or type(rev) is not int or rev<0 or rev>2**53
                or not isinstance(rid,str) or not re.fullmatch('[a-zA-Z0-9_-]{12,80}',rid)):
            raise ValueError("Invalid room control")
        prior = db.execute("SELECT k, rev, desired FROM commands WHERE id=?", (rid,)).fetchone()
        if command.get("key") != k or (prior and prior != (k,rev,desired)):
            return dict(now, ok=False, conflict=True)
        if prior:
            return dict(now, ok=True, replay=True)
        if now['rev'] != rev:
            return dict(now, ok=False, conflict=True)
        if desired != now['frozen']:
            db.execute("INSERT OR REPLACE INTO policy VALUES(?,?,?,?)",
                       (k,rev+1,int(desired),max(now["cutoff"],time.time())))
            if TG.fullmatch(room):
                if desired:
                    db.execute("DELETE FROM meta WHERE k=?", ("thaw:"+k,))
                else:
                    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("thaw:"+k,str(rev+1)))
        db.execute("INSERT INTO commands VALUES(?,?,?,?)", (rid,k,rev,desired))
        return dict(_read(db,k),ok=True)

def blocked(tree, room, *, when=None, mid=None, account=None, generation=None):
    if not tree or not _path(tree).exists():
        return False
    with _db(tree) as db:
        try:
            k = _identity(db, str(room), account)
        except ValueError:
            return True
        now = _read(db,k)
        if mid and db.execute("SELECT 1 FROM skipped WHERE k=? AND mid=?", (k,str(mid))).fetchone():
            return True
        high = db.execute("SELECT v FROM meta WHERE k=?", ("high:"+k,)).fetchone() if mid else None
        skip = (now['frozen'] or now['syncing']
                or (high and (not str(mid).isdecimal() or int(mid) <= int(high[0])))
                or (generation is not None and generation!=(k,now["rev"]))
                or (when is not None and now['cutoff'] and float(when)<=now['cutoff']))
    if skip and mid:
        with _db(tree, True) as db:
            db.execute("INSERT OR IGNORE INTO skipped VALUES(?,?)",(k,str(mid)))
    return bool(skip)

def generation(tree, room, account=None):
    if not tree or not _path(tree).exists():
        return None
    with _db(tree) as db:
        k = _identity(db,str(room),account)
        return k, _read(db,k)['rev']
