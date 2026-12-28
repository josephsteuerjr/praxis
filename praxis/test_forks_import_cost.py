"""SQLite import phases and full verification, using only synthetic rows."""
import contextlib
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import forks_runtime as runtime


class ImportCost(unittest.TestCase):
    def setUp(self):
        # Exercise the transaction and admission code without a live Store,
        # application directories, startup hooks or POSIX lease dependencies.
        self.store = runtime.Store.__new__(runtime.Store)
        self.store.lock = contextlib.nullcontext()
        self.store.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        db = self.store.db = sqlite3.connect(self.store.root / 'lab.db', isolation_level=None)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA temp_store=FILE')

    def test_statement_journal_only_and_rollback(self):
        db = self.store.db
        db.execute('CREATE TABLE a(x UNIQUE)')
        journal = db.execute('PRAGMA journal_mode').fetchone()[0]
        trace = []
        db.set_trace_callback(trace.append)
        with self.assertRaises(sqlite3.IntegrityError), self.store.transaction(importing=True):
            # The staging tables must remain spillable even during this txn.
            self.assertEqual(db.execute('PRAGMA temp_store').fetchone()[0], 1)
            db.execute('CREATE TEMP TABLE staging(x)')
            db.execute('INSERT INTO a VALUES(1)')
            db.execute('INSERT INTO a VALUES(2),(1)')
        self.assertLess(trace.index('PRAGMA temp_store=MEMORY'), trace.index('BEGIN IMMEDIATE'))
        self.assertLess(trace.index('BEGIN IMMEDIATE'), trace.index('PRAGMA temp_store=1'))
        self.assertFalse(db.in_transaction)
        self.assertEqual(db.execute('SELECT * FROM a').fetchall(), [])
        self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], journal)
        self.assertEqual(db.execute('PRAGMA synchronous').fetchone()[0], 2)
        self.assertEqual(db.execute('PRAGMA temp_store').fetchone()[0], 1)

    def test_existing_temp_data_survives_import(self):
        db = self.store.db
        db.execute('CREATE TEMP TABLE keep(x)')
        db.execute('INSERT INTO keep VALUES(17)')
        with self.store.transaction(importing=True):
            self.assertEqual(db.execute('SELECT x FROM keep').fetchone()[0], 17)
        self.assertEqual(db.execute('SELECT x FROM keep').fetchone()[0], 17)

    def test_scan_in_transaction_still_verifies_every_body_and_locator(self):
        db = self.store.db
        db.execute('CREATE TABLE ev(id PRIMARY KEY, body)')
        db.execute('CREATE TABLE locator(id PRIMARY KEY, day, offset, size, digest)')
        db.execute('CREATE TABLE source(path PRIMARY KEY, size, digest)')
        db.execute('CREATE TABLE route(chat,place)')
        day = self.store.root / '2026-12-26.jsonl'
        self.enterContext(patch('memory_provenance._publication_paths', return_value=([day], [], None)))
        chain, data = b'', b''
        for eid in ('compact', 'escaped'):
            obj = {'id': eid, 'text': 'Я\u2028здесь', 'flag': False}
            body = json.dumps(obj, ensure_ascii=False, separators=(',', ':'))
            line = ((body if eid == 'compact' else json.dumps(obj)) + '\n').encode()
            db.execute('INSERT INTO ev VALUES(?,?)', (eid, body))
            db.execute('INSERT INTO locator VALUES(?,?,?,?,?)',
                       (eid, day.name, len(data), len(line), hashlib.sha256(line).hexdigest()))
            chain = runtime._hash(chain, line)
            data += line
        day.write_bytes(data)
        db.execute('INSERT INTO source VALUES(?,?,?)', (day.name, len(data), chain))
        with self.store.transaction():
            self.store._scan()
        for sql in ("UPDATE ev SET body=replace(body,'false','0') WHERE id='escaped'",
                    "UPDATE ev SET body='{}' WHERE id='escaped'",
                    "UPDATE locator SET offset=offset+1 WHERE id='compact'"):
            with self.subTest(sql=sql), self.assertRaisesRegex(RuntimeError, 'locator mismatch'), \
                    self.store.transaction():
                db.execute(sql)
                self.store._scan()
