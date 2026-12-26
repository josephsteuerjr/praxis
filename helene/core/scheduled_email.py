"""One-shot scheduled mail for the edition, independent of reminder tasks.

Adapted from Praxis's per-occurrence outbox. The producer supplies a stable
id; the immutable intent, cancel decision and attempt journal share one local
transaction boundary. Nothing ever promotes a legacy alarm into an SMTP job.
The runner holding the data tree calls recover() once, before starting its
only pump. An interrupted DATA phase is unknown, never automatic retry.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
from email.headerregistry import Address
import json
from pathlib import Path
import re
import sqlite3
import time

import mailer


class InvalidIntent(ValueError):
    pass


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', value):
        raise InvalidIntent('invalid_id')
    return value


def _intent(to, subject, body, when):
    if not all(isinstance(field, str) and field.strip() for field in (to, subject, body, when)):
        raise InvalidIntent('missing_fields')
    try:
        addr = Address(addr_spec=to)
        if not addr.domain or not addr.username or addr.addr_spec != to or not to.isascii():
            raise ValueError
    except Exception as exc:
        raise InvalidIntent('invalid_address') from exc
    if any(c in subject for c in '\r\n\x00') or '\x00' in body:
        raise InvalidIntent('invalid_content')
    try:
        deadline = dt.datetime.fromisoformat(when.replace('Z', '+00:00'))
        if deadline.tzinfo is None:
            raise ValueError
        due = deadline.timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise InvalidIntent('invalid_when') from exc
    return due, json.dumps(dict(to=to, subject=subject, body=body, when=when), ensure_ascii=False)


def account():
    cfg = mailer._cfg()
    return cfg['addr'], cfg['smtp_host'], cfg['smtp_port']


class ScheduledEmailLedger:
    def __init__(self, tree, *, owner_stamp, clock=time.time):
        self.path = Path(tree) / 'memory' / '.control' / 'scheduled-email.sqlite'
        self.owner_stamp = owner_stamp
        self.clock = clock

    @contextmanager
    def _transaction(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS letters (
                id TEXT PRIMARY KEY, due REAL NOT NULL, account TEXT NOT NULL,
                intent TEXT NOT NULL, state TEXT NOT NULL, owner TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS events (
                id TEXT NOT NULL, at REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS events_id ON events(id)')
            db.execute('CREATE INDEX IF NOT EXISTS letters_due ON letters(state,due)')
            yield db
            db.commit()
        finally:
            db.close()  # Roll back a failed transaction, including partial journal writes.

    def _record(self, db, key, state, detail=''):
        db.execute('UPDATE letters SET state=? WHERE id=?', (state, key))
        db.execute('INSERT INTO events VALUES (?,?,?,?)', (key, self.clock(), state, detail))

    def _get(self, db, key):
        row = db.execute('SELECT * FROM letters WHERE id=? AND owner=?',
                         (_id(key), self.owner_stamp())).fetchone()
        if row is None:
            raise InvalidIntent('not_found')
        return row

    @staticmethod
    def _summary(row):
        intent = json.loads(row['intent'])
        return dict(id=row['id'], state=row['state'], sender=json.loads(row['account'])[0],
                    to=intent['to'], subject=intent['subject'], when=intent['when'])

    def schedule(self, key, *, to, subject, body, when, owner):
        key = _id(key)
        due, intent = _intent(to, subject, body, when)
        sender = json.dumps(account())
        with self._transaction() as db:
            if not owner or owner != self.owner_stamp():
                raise InvalidIntent('owner_changed')
            old = db.execute('SELECT * FROM letters WHERE id=?', (key,)).fetchone()
            if old:
                if old['owner'] != owner or old['intent'] != intent or old['account'] != sender:
                    raise InvalidIntent('intent_conflict')
                return dict(self._summary(old), created=False)
            if due <= self.clock():
                raise InvalidIntent('past_deadline')
            db.execute('INSERT INTO letters VALUES (?,?,?,?,?,?)', (key, due, sender, intent, 'pending', owner))
            self._record(db, key, 'pending')
            return dict(self._summary(self._get(db, key)), created=True)

    def status(self, key):
        with self._transaction() as db:
            result = self._summary(self._get(db, key))
            result['events'] = [dict(row) for row in db.execute(
                'SELECT at,state,detail FROM events WHERE id=? ORDER BY rowid', (key,))]
            return result

    def recent(self):
        with self._transaction() as db:
            rows = db.execute('SELECT * FROM letters WHERE owner=? ORDER BY rowid DESC LIMIT 21',
                              (self.owner_stamp(),)).fetchall()
            return dict(items=[self._summary(row) for row in rows[:20]], more=len(rows) > 20)

    def cancel(self, key):
        with self._transaction() as db:
            if self._get(db, key)['state'] == 'pending':
                self._record(db, key, 'cancelled')
            row = self._get(db, key)
            return dict(self._summary(row), cancelled=row['state'] == 'cancelled')

    def recover(self):
        with self._transaction() as db:
            for row in db.execute("SELECT id FROM letters WHERE state='in_flight'").fetchall():
                self._record(db, row['id'], 'unknown', 'interrupted')

    def tick(self, enabled):
        """One due occurrence. Cancellation wins until the commit before send_message.

        No network under a database lock. A shutdown after claim but before the
        local receipt cannot distinguish delivery from non-delivery on restart.
        """
        if not enabled():
            return
        sender = json.dumps(account())
        with self._transaction() as db:
            row = db.execute("SELECT * FROM letters WHERE state='pending' AND due<=? ORDER BY due LIMIT 1",
                             (self.clock(),)).fetchone()
            if not row:
                return
            key = row['id']
            if row['owner'] != self.owner_stamp():
                self._record(db, key, 'not_sent', 'owner_changed')
                return
            if row['account'] != sender:
                self._record(db, key, 'not_sent', 'sender_changed')
                return
        intent = json.loads(row['intent'])
        claimed = withheld = False

        def before_transfer(actual):
            nonlocal claimed, withheld
            withheld = True
            with self._transaction() as db:
                if (not enabled() or json.dumps(actual) != sender or self._get(db, key) != row
                        or self.clock() < row['due']):
                    return False
                self._record(db, key, 'in_flight')
            claimed = True
            return True

        try:
            response = mailer.as_delivery_result(mailer.send(
                intent['to'], intent['subject'], intent['body'], before_transfer=before_transfer))
            state, detail = response.outcome, response.kind
        except Exception as exc:
            state, detail = 'unknown', type(exc).__name__
        if withheld and not claimed:
            return  # Suppressed during login or claim failure; do not consume a pending job.
        with self._transaction() as db:
            # Preserve the outcome for the original owner even if the profile
            # changed while SMTP was in flight. The new owner cannot read it.
            current = db.execute('SELECT * FROM letters WHERE id=?', (key,)).fetchone()
            if (claimed and current['state'] == 'in_flight') or (not claimed and current == row):
                self._record(db, key, state, detail)
