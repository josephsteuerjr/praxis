"""Synthetic inputs and probes for bench_increment. No provider, network or live data.

The old bulk-only lab CLI is retired. Run bench_increment.py --help instead.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from collections import Counter, deque
from types import SimpleNamespace
from unittest.mock import patch


HOT = 400
SQL_STEP = 100
BASE_TS = 1_700_000_000
OTHERS = ('-1009999999999', '-1009999999998')
PARENTS = ('ORDER_PARENT_LEFT', 'ORDER_PARENT_RIGHT')


@contextlib.contextmanager
def fixture(root):
    # Select the sandbox and dummy session BEFORE importing the application.
    for key in list(os.environ):
        if key.startswith(('GLM_', 'OPENAI_', 'ANTHROPIC_', 'TELEGRAM_')):
            del os.environ[key]
    os.environ.update(PRAXIS_TEST_BASE=str(root), TELEGRAM_API_ID='1', TELEGRAM_API_HASH='x')
    import praxis_test
    if Path(praxis_test.TEST_BASE) != root:
        raise RuntimeError('wrong test root')
    os.environ['PRAXIS_AUTO_RECALL_K'] = '0'
    import test_coverage_vs_current as base
    import test_group_compact_roundtrip as rt
    case = rt.OrdinaryGroupCompact()
    try:
        with patch.object(base, 'tempfile', SimpleNamespace(mkdtemp=lambda **kw: str(root))):
            case.setUp()
        os.environ.update(PRAXIS_TOOLS_POINTERS='off', PRAXIS_FRAME_V6='serve')
        case.assertEqual(rt.ml.MEM_DIR, root / 'memory')
        # Keep the test policy and dummy transport, but use the real on-disk layout.
        rt.gc.GROUPS_DIR = rt.ml.MEM_DIR / 'groups'
        rt.fe.STORE = rt.ml.MEM_DIR / '.state' / 'epoch'
        yield rt
    finally:
        # One CLI invocation per process. Base.tearDown would delete the dataset.
        case.doCleanups()


def _row(ml, room, mid, ts, token, own=False):
    actor, direction = ('Praxis', 'out') if own else ('Alice', 'in')
    stamp = ml._utc_iso(ts)
    return dict(schema='praxis.life.event.v1', id=ml._id('evt', ts), ts=stamp,
                kind='conversation_message', stream=room, chat_id=room,
                actor=actor, direction=direction, text=f'{actor}: {token}',
                source='telegram', source_id=str(mid), salience=2, refs=[],
                meta=dict(is_dm=False, time_quality='observed', observed_at=stamp),
                dedupe_key=f'telegram:{room}:{mid}:{direction}')


def _archive(gc, room, mid, ts, text, *, own=False, topic=None):
    row = dict(schema=gc.SCHEMA_MESSAGE, kind='message', peer_id=room,
               topic_id=topic, topic_title='', message_id=mid, sender_id=3 if own else 2,
               sender_name='Praxis' if own else 'Alice', reply_to_message_id=None,
               timestamp=gc._iso(ts), edited_at=None, revision_order=0, text=text,
               media='', outgoing=own, origin='live')
    sid, direction, line = gc.epoch_life_signature(row)
    row['life_source'] = dict(source_id=sid, direction=direction, line=line)
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n'


def write_sources(rt, n, leaf, neighbors, mirror):
    """Stream Life + producer-stamped Telegram JSONL and ordinary Markdown.

    Last three leaves A,B,C have parents AB and BC. B is shared. Two unrelated
    rooms use the same Telegram numbers to catch accidental cross-peer elections.
    """
    import telegram_routes as tr
    ml, room = rt.ml, rt.ROOM
    tr.observe(room, kind='get_forum_topics_ok', message_id=1)
    if tr.read_scope(room).members != frozenset({None}):
        raise AssertionError('expected a split forum')
    ml.EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    path = rt.gc.archive_path(room)
    path.parent.mkdir(parents=True, exist_ok=True)
    ids, last = [], deque(maxlen=3)
    archive_count = 0
    with path.open('x', encoding='utf8') as archive, contextlib.ExitStack() as files:
        day = None
        for mid in range(1, n + HOT + 1):
            ts = BASE_TS + mid
            own = mid - n in (51, 398)
            marker = f'archive_{mid:08d}' if mid <= n else f'hot_{mid - n:04d}'
            row = _row(ml, room, mid, ts, marker, own)
            stamp = row['ts']
            if day != stamp[:10]:
                files.close()
                day = stamp[:10]
                handle = files.enter_context(ml._event_file(ts).open('x', encoding='utf8'))
            handle.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
            if mirror or mid in (1, n - leaf, n) or mid > n:
                archive.write(_archive(rt.gc, room, mid, ts, marker, own=own))
                archive_count += 1
            if mid > n:
                continue
            if not ids:
                first_ts = stamp
            ids.append(row['id'])
            if len(ids) == leaf:
                last.append(ml._write_compact(
                    room, {'summary': f'Сводка группы recap_{mid:08d}'}, tier=1, depth=1,
                    source_events=ids, source_compacts=[], event_count=leaf, continued=False,
                    first_ts=first_ts, last_ts=stamp))
                ids = []
        for other in OTHERS:
            for i in (1, n - leaf, n + 399):
                handle.write(json.dumps(_row(ml, other, i, ts, f'OTHER_{i}')) + '\n')
        for i in range(neighbors):
            archive.write(_archive(rt.gc, room, n + 9000 + i, ts,
                                   f'FOREIGN_{i:06d}' + 'Я' * 315, topic=7))
    for token, a, b in zip(PARENTS, last, list(last)[1:]):
        ml._write_compact(room, {'summary': token}, tier=2, depth=2, source_events=[],
                          source_compacts=[a['id'], b['id']], event_count=leaf * 2,
                          continued=False, first_ts=a['first_ts'], last_ts=b['last_ts'])
    return dict(archive_general=archive_count, archive_bytes=path.stat().st_size,
                life_days=len(list(ml.EVENTS_DIR.glob('*.jsonl'))),
                predecessor=last[-1]['id'], leaves=n // leaf, extra_parents=len(PARENTS))


class Meter:
    """One process. Includes process-wide I/O, Python opens and SQLite VM ticks.

    No profiler or per-statement trace during the million-row import. Query shapes
    for plans are taken only from executed Connection.execute/executemany calls
    on the active Store, without retaining arguments or large expanded SQL.
    """
    def __init__(self, root):
        self.root = str(root) + '/'
        self.ticks = 0
        self.recall_ticks = 0
        self.counts = Counter()
        self.scans = set()
        self.queries = Counter()
        self.probe = None
        sys.addaudithook(self.audit)

    def audit(self, event, args):
        if event not in ('open', 'os.scandir', 'os.listdir') or not args:
            return
        path = args[0]
        if not isinstance(path, str) or not path.startswith(self.root):
            return
        section = ('events' if '/life/events' in path else
                   'compacts' if '/life/compacts' in path else
                   'groups' if '/groups/' in path else 'other')
        self.counts[section + ('_open' if event == 'open' else '_list')] += 1
        if self.probe is not None and event != 'open' and section in ('events', 'compacts'):
            frame = sys._getframe(1)
            trace = []
            while frame and len(trace) < 12:
                trace.append(f'{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}')
                frame = frame.f_back
            self.scans.add(' ← '.join(trace))

    def tick(self):
        self.ticks += 1
        return 0

    def recall_tick(self):
        self.recall_ticks += 1
        return 0

    @contextlib.contextmanager
    def instrument(self, store):
        """Install before opening: startup verification counts as work too."""
        meter, connect = self, sqlite3.connect

        class Connection(sqlite3.Connection):
            def execute(self, sql, *params, **kwargs):
                if self is meter.probe:
                    meter.queries[sql] += 1
                return super().execute(sql, *params, **kwargs)

            def executemany(self, sql, *params, **kwargs):
                if self is meter.probe:
                    meter.queries[sql] += 1
                return super().executemany(sql, *params, **kwargs)

        def opened(database, *args, **kwargs):
            primary = str(database) == str(store.path)
            if primary:
                kwargs.setdefault('factory', Connection)
            db = connect(database, *args, **kwargs)
            if primary:
                db.set_progress_handler(self.tick, SQL_STEP)
            elif str(database) == str(store.path.with_suffix('.recall.sqlite3')):
                db.set_progress_handler(self.recall_tick, SQL_STEP)
            return db

        with patch.object(sqlite3, 'connect', opened):
            yield
        self.probe = None

    def plans(self, db):
        self.probe = None
        result = []
        for sql, count in self.queries.items():
            if not re.match(r'\s*(SELECT|WITH|DELETE|UPDATE|INSERT)\b', sql, re.I):
                continue
            # EXPLAIN doesn't run the operation. No application values recorded.
            try:
                plan = [r[3] for r in db.execute('EXPLAIN QUERY PLAN ' + sql, [None] * sql.count('?'))]
            except sqlite3.Error as exc:
                plan = [f'plan unavailable: {exc}']
            if plan:
                result.append(dict(sql=' '.join(sql.split()), calls=count, plan=plan))
        return result

    def sample(self):
        import resource
        raw = Path('/proc/self/io').read_text(encoding='ascii')
        io = {k: int(v) for k, v in (line.split(':') for line in raw.splitlines())}
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return dict(ns=time.perf_counter_ns(), peak_rss_kib=peak,
                    sql_ticks=self.ticks, recall_ticks=self.recall_ticks, **io, **self.counts)


def delta(start, end):
    result = {k: v - start.get(k, 0) for k, v in end.items() if k not in ('ns', 'peak_rss_kib')}
    return dict(ms=round((end['ns'] - start['ns']) / 1e6, 3),
                peak_rss_kib=end['peak_rss_kib'], **result)


if __name__ == '__main__':
    from bench_increment import main
    main()
