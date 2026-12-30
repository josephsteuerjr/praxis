"""One analytical SQLite statement on the activity index, without rewriting SQL.

The caller exclusively owns a dedicated RAM connection (temp_store=MEMORY,
trusted functions including original(), no other authorizer/progress hooks).
Paging replays the query: use a stable ORDER BY and unchanged inputs. A VM
progress handler is cooperative, not a hard deadline inside a single SQL
operation or a Python function. The SQLite length limit bounds individual
values and encoded records, not the working set of an arbitrary join or sort.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import math
import sqlite3 as sql3
from time import monotonic


_VALUE_BYTES = 16 * 1024 * 1024
_READ = {sql3.SQLITE_SELECT, sql3.SQLITE_READ, sql3.SQLITE_RECURSIVE}
_METADATA = {'table_list', 'table_info', 'table_xinfo', 'index_list', 'index_info',
             'index_xinfo', 'foreign_key_list', 'foreign_key_check', 'database_list',
             'collation_list', 'function_list', 'module_list', 'pragma_list', 'compile_options'}


def _authorize(action, first, second, database, source):
    if action in _READ:
        return sql3.SQLITE_OK
    if action == sql3.SQLITE_FUNCTION and second.lower() not in ('load_extension', 'fts3_tokenizer'):
        return sql3.SQLITE_OK
    if action == sql3.SQLITE_PRAGMA:
        name = first.lower()
        if name in _METADATA or (second is None and name in ('schema_version', 'user_version', 'data_version')):
            return sql3.SQLITE_OK
    # Older SQLite reports UPDATE while declaring virtual columns for
    # json_each / pragma_table_info. query_only prevents actual schema writes.
    if action == sql3.SQLITE_UPDATE and first == 'sqlite_master':
        return sql3.SQLITE_OK
    return sql3.SQLITE_DENY


def _pieces(row):
    """Compact JSON in small pieces: escaping a large string can multiply its size."""
    yield '['
    for i, value in enumerate(row):
        if i:
            yield ','
        if isinstance(value, bytes):
            yield '{"hex":"'
            for k in range(0, len(value), 8192):
                yield value[k:k+8192].hex()
            yield '"}'
        elif isinstance(value, str):
            yield '"'
            for k in range(0, len(value), 8192):
                yield json.dumps(value[k:k+8192], ensure_ascii=False)[1:-1]
            yield '"'
        elif isinstance(value, float) and not math.isfinite(value):
            yield json.dumps({'real': str(value)}, separators=(',', ':'))
        else:
            yield json.dumps(value, allow_nan=False)
    yield ']'


def _page(cursor, offset, limit, max_chars, row_start, check):
    if not cursor.description:
        raise ValueError('expected a statement returning columns')
    rows = []
    result = dict(ok=True, columns=[col[0] for col in cursor.description], rows=rows,
                  next_offset=None, truncated=False)
    for position, row in enumerate(cursor):
        check()
        if position < offset:
            continue
        if len(rows) == limit:
            return dict(result, truncated=True, next_offset=position)
        size = 0
        parts = []
        for piece in _pieces(row):
            if len(piece) >= 8192:
                check()
            end = size + len(piece)
            if end > row_start and size < row_start + max_chars:
                parts.append(piece[max(0, row_start-size):row_start+max_chars-size])
            size = end
            if rows and size > max_chars:
                return dict(result, truncated=True, next_offset=position)
        if row_start >= size:
            raise ValueError('row_start is past this JSON row')
        text = ''.join(parts)
        if row_start or size > max_chars:
            more = row_start + len(text) < size
            following = position if more else (position + 1 if next(cursor, None) is not None else None)
            return dict(result, truncated=True, next_offset=following, row_start=row_start,
                        row_fragment=text, row_chars=size,
                        next_row_start=row_start + len(text) if more else None)
        rows.append(json.loads(text))
        max_chars -= size + 1  # comma before the next row
    if row_start:
        raise ValueError('no row at offset for row_start')
    return result


def query(db, sql: str, *, params=(), offset=0, limit=100, max_chars=50000,
          timeout=15, stopped=lambda: False, row_start=0):
    """Return JSON-ready columns and positional rows; errors never return a partial page.

    max_chars budgets the compact JSON row payload (excluding outer brackets,
    column names and envelope). BLOBs use {"hex": ...}, infinities {"real": ...}.
    A row that cannot fit alone is returned as row_fragment instead of rows.
    Concatenate fragments until next_row_start is None, then decode the JSON
    array. Continue at next_offset (None = end) and row_start=next_row_start or 0.
    """
    failure = dict(ok=False, columns=[], rows=[], next_offset=None, truncated=False)
    reason = None

    def progress():
        nonlocal reason
        if not reason:
            if stopped():
                reason = 'stopped'
            elif monotonic() >= deadline:
                reason = 'timeout'
        return bool(reason)

    def check():
        if progress():
            raise InterruptedError(reason)

    try:
        if not isinstance(sql, str) or not sql.strip() or isinstance(params, (str, bytes)):
            raise ValueError('expected SQL and positional or named parameters')
        if any(type(n) is not int or n < 0 for n in (offset, row_start, limit, max_chars)) or not limit or not max_chars:
            raise ValueError('offset and row_start must be nonnegative; limit and max_chars positive integers')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError('timeout must be finite and nonnegative')
        deadline = monotonic() + timeout
        check()
        with closing(db.cursor()) as gate, ExitStack() as restore:
            gate.row_factory = None
            if not gate.execute('PRAGMA query_only').fetchone()[0]:
                gate.execute('PRAGMA query_only=ON')
                restore.callback(gate.execute, 'PRAGMA query_only=OFF')
            previous = db.getlimit(sql3.SQLITE_LIMIT_LENGTH)
            if previous > _VALUE_BYTES:
                db.setlimit(sql3.SQLITE_LIMIT_LENGTH, _VALUE_BYTES)
                restore.callback(db.setlimit, sql3.SQLITE_LIMIT_LENGTH, previous)
            db.set_authorizer(_authorize)
            restore.callback(db.set_authorizer, None)
            db.set_progress_handler(progress, 2000)
            restore.callback(db.set_progress_handler, None, 0)
            with closing(db.cursor()) as cursor:
                cursor.row_factory = None
                cursor.execute(sql, params)
                page = _page(cursor, offset, limit, max_chars, row_start, check)
                check()
                return page
    except (sql3.Error, InterruptedError, ValueError, TypeError, OverflowError) as exc:
        if getattr(exc, 'sqlite_errorcode', None) == sql3.SQLITE_TOOBIG:
            return dict(failure, reason='value_too_large', error=f'{exc}; select a smaller value or original(id,offset,bytes)')
        return dict(failure, reason=reason or ('sql' if isinstance(exc, sql3.Error) else 'invalid_request'),
                    error=reason or str(exc))
