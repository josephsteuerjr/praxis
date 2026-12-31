"""Synthetic Linux-only scaling check. No real profile, API, model or network."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import json
import sqlite3
import statistics
import tempfile
import time
from unittest.mock import patch

import forks_activity as catalog
import forks_activity_facts as facts
import forks_activity_read as reader
import forks_activity_query as query
import forks_activity_worker as background
import forks_run_review as review
from run_context import RunContext
from types import SimpleNamespace
from run_manager import RunManager


def measure(size):
    with tempfile.TemporaryDirectory() as tmp:
        pin = SimpleNamespace(source='result-0001')
        base = Path(tmp).resolve()
        manager = RunManager(base)
        rid = 'sample000000'
        ctx = RunContext.create(run_id=rid, kind='chat_turn', goal='synthetic', scope='owner',
                                principal_id='42', origin_chat_id='42', delivery_chat_id='42', origin_message_ids=[7])
        manager.create(ctx, 'fixture')
        manager.transition(rid, 'running')
        manager.append_event(rid, 'model_started', call_id='m')
        manager.append_event(rid, 'model_completed', call_id='m', model='voice-1')
        manager.start_tool(rid, 'c', 'inspect', {}, side_effect=False)
        ref = manager.store_result(rid, 'synthetic', call_id='c', name='inspect', metadata={'outcome': 'ok'})
        manager.transition(rid, 'done')
        source = manager.path(rid)
        # Replicate a real, small RunManager journal. Unselected bodies omitted:
        # they must never be needed for indexing these structural events.
        template = [(name, (source / name).read_bytes()) for name in ('manifest.json', 'events.jsonl')]
        for i in range(1, size):
            new = f'sample{i:06d}'
            directory = source.with_name(new)
            directory.mkdir()
            for name, raw in template:
                (directory / name).write_bytes(raw.replace(rid.encode(), new.encode()))
        start = time.perf_counter()
        assert catalog.refresh(base, '42')['updated'] == size
        build = time.perf_counter() - start
        root = base / 'memory'
        catalog.access(root, '42', 'on')
        store = SimpleNamespace(root=root, check=lambda: None)
        def find(term):
            return query.navigate(store, '42', action='filter', address='', version='', query=term,
                                  limit=5, offset=0, link_version='')
        with patch.object(facts, 'load', wraps=facts.load) as loads:
            start = time.perf_counter()
            assert not find('tool:absent outcome:failed after:model_completed')['results']
            miss = 1000 * (time.perf_counter() - start)
            loads.assert_not_called()
            start = time.perf_counter()
            page = find('tool:inspect outcome:ok after:model_completed')
            hot = 1000 * (time.perf_counter() - start)
            assert len(page['results']) == 5 and page['next_offset'] == 5 and loads.call_count == 6
        w = background._Worker(root, '42', catalog.permission(root, '42'))
        # Simulate previously seen unmodified directories; the actual startup
        # reads every present run in batches. Measure the steady-state sweep.
        w.known = {p.name: (background._stamp(w.runs, p.parent.name, p.name),) for p in source.parent.iterdir() if p.is_dir()}
        with patch.object(facts, 'load', wraps=facts.load) as loads:
            start = time.perf_counter()
            w.sweep()
            sweep = 1000 * (time.perf_counter() - start)
            loads.assert_not_called()
        times, seeks, changes = [], [], []
        seen = Counter()
        original = facts.load

        def load(b, owner, run):
            seen[run] += 1
            return original(b, owner, run)

        def replace(db, row):
            before = db.total_changes
            real_replace(db, row)
            changes.append(db.total_changes - before)

        real_replace = catalog._replace
        with patch.object(facts, 'load', load), patch.object(catalog, '_replace', replace), \
             patch.object(review, '_existing', side_effect=AssertionError('unexpected inventory')):
            for i in range(7):
                manager.append_event(rid, 'observation', index=i)
                start = time.perf_counter()
                assert catalog.refresh(base, '42', [rid])['updated'] == 1
                times.append(1000 * (time.perf_counter() - start))
                start = time.perf_counter()
                with catalog._index(root, '42') as db:
                    [(hit, digest)] = reader._candidates(db, {rid: [pin]}, ('in', 7), {'tool': 'inspect', 'model': 'voice-1'})
                snapshot, data = facts.load(base, '42', hit)
                assert digest == data['version'] and ref['result_id'] in snapshot.refs
                seeks.append(1000 * (time.perf_counter() - start))
        assert seen == {rid: 14} and len(set(changes)) == 1
        with catalog._index(root, '42') as db:
            assert db.execute('SELECT count(*) FROM run').fetchone()[0] == size
            assert db.execute('SELECT count(*) FROM step').fetchone()[0] == 4 * size
            sample = {f'sample{i:06d}': [pin] for i in range(size - 64, size)}
            work = Counter()
            for term in ('tool', 'outcome'):
                db.set_progress_handler(lambda: work.update([term]), 1)
                assert not list(reader._candidates(db, sample, None, {term: 'absent'}))
                db.set_progress_handler(None, 0)
            pages = db.execute('PRAGMA page_count').fetchone()[0]
            page_size = db.execute('PRAGMA page_size').fetchone()[0]
        return dict(runs=size, buckets=1, steps=4 * size, sqlite=sqlite3.sqlite_version,
                    sqlite_bytes=pages * page_size, build_s=round(build, 3), trials=len(times),
                    refresh_median_ms=round(statistics.median(times), 3), changes=changes[0],
                    journals_per_delta=1, negative_64_vm_steps=dict(work),
                    activity_miss_ms=round(miss, 3), activity_miss_wals=0,
                    activity_first_page_ms=round(hot, 3), activity_first_page_wals=6,
                    unchanged_sweep_ms=round(sweep, 3), unchanged_sweep_wals=0,
                    candidate_and_wal_median_ms=round(statistics.median(seeks), 3))


if __name__ == '__main__':
    for count in (100, 10000):
        print(json.dumps(measure(count)), flush=True)
