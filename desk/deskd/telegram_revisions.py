"""Durable, account-scoped revision intents for Telegram. Store no message bodies."""
from contextlib import contextmanager, closing
from pathlib import Path
import sqlite3

def path(tree):
    return Path(tree)/'memory/.state/telegram-revisions.sqlite3'

@contextmanager
def _db(tree):
    p=path(tree)
    p.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(p)) as db:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS changes(
                    account TEXT, peer TEXT, mid TEXT, room TEXT, revision INTEGER, pending INTEGER,
                    PRIMARY KEY(account,peer,mid))""")
            yield db

def before(tree,account,room,mid,revision):
    with _db(tree) as db:
        db.execute("""INSERT INTO changes VALUES(?,?,?,?,?,1)
              ON CONFLICT(account,peer,mid) DO UPDATE SET revision=excluded.revision,
              pending=1,room=excluded.room WHERE changes.revision>=0
              AND (excluded.revision<0 OR excluded.revision>=changes.revision)""",
              (account,room.partition('__topic__')[0],str(mid),room,revision))

def status(tree,account,room,mid):
    if not path(tree).is_file():
        return None
    with _db(tree) as db:
        return db.execute('SELECT revision,pending FROM changes WHERE account=? AND peer=? AND mid=?',
                  (account,room.partition('__topic__')[0],str(mid))).fetchone()

def peer_status(tree, account, room):
    """One consistent observation for a group tape, not one connection per row."""
    if not path(tree).is_file():
        return {}
    with _db(tree) as db:
        return {mid: (revision, pending) for mid, revision, pending in db.execute(
            'SELECT mid,revision,pending FROM changes WHERE account=? AND peer=?',
            (account, room.partition('__topic__')[0]))}

def complete(tree,account,room,mid,revision):
    with _db(tree) as db:
        if revision == 0:
            db.execute("DELETE FROM changes WHERE account=? AND room=? AND mid=? AND revision=0",
                       (account,room,str(mid)))
            return
        db.execute('UPDATE changes SET pending=0 WHERE account=? AND room=? AND mid=? AND revision=?',
                   (account,room,str(mid),revision))

def require_settled(tree):
    """An offline storage transition must not outlive an in-flight edit."""
    p = path(tree)
    try:
        p.stat()
    except FileNotFoundError:
        return
    with closing(sqlite3.connect(p.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('SELECT 1 FROM changes WHERE pending IS NOT 0 LIMIT 1').fetchone():
            raise RuntimeError('Finish pending Telegram revisions before switching Life storage')


def pending(tree,account):
    if not path(tree).is_file():
        return []
    with _db(tree) as db:
        return db.execute('SELECT room,mid,revision FROM changes WHERE account=? AND pending=1',
                          (account,)).fetchall()
