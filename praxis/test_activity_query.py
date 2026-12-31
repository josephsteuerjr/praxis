"""Synthetic, single-connection tests; no profile, worker or external databases."""
import json
import sqlite3
import unittest

from activity_query import query


_SPIN = '''WITH RECURSIVE seq(n) AS (VALUES(0) UNION ALL SELECT n+1 FROM seq)
           SELECT sum(n) FROM seq'''


class ActivityQuery(unittest.TestCase):
    def setUp(self):
        self.db = db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('CREATE TABLE record(id INTEGER PRIMARY KEY, body TEXT)')
        db.executemany('INSERT INTO record VALUES (?,?)', [(1, '[2,3]'), (2, '[4]')])

        def original(rid):
            return db.execute('SELECT body FROM record WHERE id=?', (rid,)).fetchone()[0]

        db.create_function('original', 1, original)
        db.create_function('original', 3, lambda rid, start, size: original(rid)[start:start+size])

    def page(self, sql, **kwargs):
        result = query(self.db, sql, **kwargs)
        self.assertTrue(result['ok'], result)
        json.dumps(result, allow_nan=False).encode('utf-8')
        return result

    def rejects(self, sql, **kwargs):
        failure = query(self.db, sql, **kwargs)
        self.assertFalse(failure['ok'], failure)
        self.assertEqual(failure['rows'], [])
        self.assertIsNone(failure['next_offset'])
        self.assertTrue(failure['error'])
        return failure['reason']

    def test_analysis_including_nested_original_reads_and_duplicate_columns(self):
        result = self.page('''-- no wrapping: CTE, bindings and trailing comment work as-is
            WITH RECURSIVE ids(k) AS (VALUES(1) UNION ALL SELECT k+1 FROM ids WHERE k < :last)
            SELECT k AS v, e.value AS v, sum(e.value) OVER (ORDER BY k, e.key) AS running
            FROM ids, json_each(original(k)) AS e ORDER BY k, e.key; -- end''', params={'last': 2})
        self.assertEqual(result['columns'], ['v', 'v', 'running'])
        self.assertEqual(result['rows'], [[1, 2, 2], [1, 3, 5], [2, 4, 9]])
        self.assertIsNone(result['next_offset'])
        self.assertEqual(self.page('SELECT original(?,1,1)', params=[2])['rows'], [['4']])
        self.assertEqual(self.page('SELECT * FROM record WHERE 0')['columns'], ['id', 'body'])

    def test_schema_metadata_and_explain(self):
        self.assertEqual(self.page('SELECT name FROM sqlite_master')['rows'], [['record']])
        self.assertEqual(self.page('PRAGMA main.schema_version')['rows'], [[1]])
        self.assertEqual(self.page('PRAGMA main.table_info(record)')['rows'][1][1], 'body')
        self.assertEqual(self.page("SELECT name FROM pragma_table_xinfo('record') ORDER BY cid")['rows'],
                         [['id'], ['body']])
        self.assertTrue(self.page('EXPLAIN QUERY PLAN SELECT * FROM record')['rows'])

    def test_read_only_even_in_a_writer_transaction(self):
        db = self.db
        before = db.total_changes
        for statement in ('INSERT INTO record VALUES (3, NULL)', 'WITH x AS (SELECT 1) DELETE FROM record',
                          'UPDATE record SET body=NULL', 'CREATE TEMP TABLE tmp(x)', 'DROP TABLE record',
                          'BEGIN', 'COMMIT', 'ROLLBACK', 'SAVEPOINT s', 'PRAGMA query_only=OFF',
                          'PRAGMA user_version=9', 'PRAGMA schema_version=9', 'PRAGMA temp_store=FILE',
                          'PRAGMA writable_schema=ON',
                          "ATTACH DATABASE ':memory:' AS other", "EXPLAIN SELECT load_extension('')",
                          'SELECT 1; DELETE FROM record'):
            with self.subTest(statement=statement):
                self.assertEqual(self.rejects(statement), 'sql')
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute('PRAGMA query_only').fetchone(), (0,))
        self.assertEqual(db.total_changes, before)
        self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (0,))
        self.assertEqual(db.execute('PRAGMA temp_store').fetchone(), (2,))
        self.assertFalse(any(name == 'other' for _, name, _ in db.execute('PRAGMA database_list')))
        self.assertEqual(db.execute('SELECT * FROM record ORDER BY id').fetchall(), [(1, '[2,3]'), (2, '[4]')])
        db.rollback()
        self.assertEqual(db.execute('SELECT count(*) FROM record').fetchone(), (0,))

    def test_limits_and_hooks_restored_after_execution_errors_stop_and_timeout(self):
        db = self.db
        previous = db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
        self.assertEqual(self.rejects('SELECT zeroblob(20*1024*1024)'), 'value_too_large')
        self.assertEqual(db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH), previous)
        self.assertEqual(self.rejects(_SPIN, timeout=.02), 'timeout')
        checks = iter((False, False, True))
        self.assertEqual(self.rejects(_SPIN, stopped=lambda: next(checks, True)), 'stopped')
        self.assertEqual(self.rejects('SELECT 1', stopped=lambda: True), 'stopped')
        self.assertEqual(self.rejects('SELECT 1', timeout=0), 'timeout')
        self.assertTrue(db.in_transaction)
        db.execute('INSERT INTO record VALUES (3, NULL)')
        # Execute enough VM instructions to notice a leaked cancellation hook.
        self.assertEqual(db.execute('''WITH RECURSIVE s(n) AS (VALUES(0) UNION ALL SELECT n+1 FROM s
                                       WHERE n<5000) SELECT max(n) FROM s''').fetchone(), (5000,))
        db.execute('PRAGMA query_only=ON')
        db.row_factory = sqlite3.Row
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4096)
        self.assertEqual(self.page('SELECT original(1)')['rows'], [['[2,3]']])
        self.assertEqual(self.rejects('SELECT zeroblob(5000)'), 'value_too_large')
        self.assertEqual(db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH), 4096)
        self.assertEqual(db.execute('PRAGMA query_only').fetchone()[0], 1)
        self.assertIs(db.row_factory, sqlite3.Row)

    def test_ordinary_pages_and_boundaries(self):
        sql = 'VALUES (1),(2),(3),(4)'
        self.assertEqual(self.page(sql, max_chars=6)['next_offset'], 1)
        self.assertEqual(self.page(sql, max_chars=7)['rows'], [[1], [2]])
        self.assertEqual(self.page(sql, limit=1, offset=2)['next_offset'], 3)
        self.assertIsNone(self.page(sql, limit=1, offset=3)['next_offset'])
        self.assertFalse(self.page(sql, offset=5)['truncated'])
        self.assertEqual(self.page("SELECT x'00ff', NULL, 1e999, -1e999")['rows'],
                         [[{'hex': '00ff'}, None, {'real': 'inf'}, {'real': '-inf'}]])

    def test_large_row_continuation_is_exact_including_unicode_escapes_blob_and_next_row(self):
        value = 'ч\n\x00"\\🙂' * 4000
        blob = bytes(range(256)) * 40
        sql = "VALUES (1,'a',NULL), (2,?,?), (3,'b',NULL)"
        args = dict(params=(value, blob), max_chars=4079)
        page = self.page(sql, **args)
        self.assertEqual(page['rows'], [[1, 'a', None]])
        self.assertEqual(page['next_offset'], 1)
        expected = json.dumps([2, value, {'hex': blob.hex()}], ensure_ascii=False, separators=(',', ':'))
        start = 0
        while start is not None:
            page = self.page(sql, offset=1, row_start=start, **args)
            self.assertTrue(page['truncated'])
            self.assertEqual(page['rows'], [])
            self.assertEqual(page['row_chars'], len(expected))
            self.assertEqual(page['row_fragment'], expected[start:start+4079])
            self.assertEqual(page['next_row_start'], start+4079 if start+4079 < len(expected) else None)
            start = page['next_row_start']
            self.assertEqual(page['next_offset'], 1 if start else 2)
        self.assertEqual(self.page(sql, offset=2, **args)['rows'], [[3, 'b', None]])
        end = self.page('SELECT ?', params=['abc'], row_start=6, max_chars=1)
        self.assertEqual(end['row_fragment'], ']')
        self.assertIsNone(end['next_row_start'])
        self.assertIsNone(end['next_offset'])

    def test_bad_requests_or_sql_have_no_results(self):
        for args in (dict(offset=-1), dict(limit=0), dict(limit=True), dict(max_chars=0),
                     dict(row_start=3), dict(row_start=1, offset=1), dict(timeout=float('nan'))):
            self.assertEqual(self.rejects('SELECT 1', **args), 'invalid_request')
        for statement in ('', ' -- comment only', 'SEL 1', 'SELECT ?', 'SELECT 1;SELECT 2'):
            self.rejects(statement)
