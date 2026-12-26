"""Synthetic identity event cache checks; run this file directly for timings."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

import identity
import memory_life as life


def reference(n=3):
    events = life.iter_events(kinds={'identity_shift', 'identity_note'})
    return [event for event in events if event.get('chat_id') is None][-n:]


def journal(folder, days, rows):
    for day in range(days):
        body = []
        for row in range(rows):
            seq = day * rows + row
            body.append(json.dumps(dict(id=f'evt-{seq}', ts=seq, text='Ю' + 'x'*256,
                                        kind='identity_shift' if row == 0 else 'conversation_message',
                                        meta={'refs': [seq]}), ensure_ascii=False))
        (folder / f'2026-12-{day+1:02d}.jsonl').write_bytes(('\n'.join(body) + '\n').encode())


class IdentityState(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE='on'))
        self.enterContext(patch.multiple(life, EVENTS_DIR=self.root, _EVENTS_CACHE={},
                                         _EVENTS_CACHE_LIMIT=1 << 20))
        self.enterContext(patch.object(identity, '_SHIFT_DAYS', {}))
        journal(self.root, 4, 12)

    def test_concurrent_readers_get_independent_rows_even_after_canonical_warmup(self):
        expected = reference()

        def mutate(_):
            rows = identity.recent_shifts(3)
            self.assertEqual(rows, expected)
            rows[-1]['meta']['refs'].append(42)

        with ThreadPoolExecutor(4) as workers:
            list(workers.map(mutate, range(16)))
        self.assertEqual(reference(), expected)
        self.assertEqual(identity.recent_shifts(3), expected)

    def test_bounded_or_disabled_cache_keeps_day_selection(self):
        with patch.object(life, '_EVENTS_CACHE_LIMIT', 5200):
            self.assertEqual(identity.recent_shifts(3), reference())
            self.assertLessEqual(sum(v[0][0] for v in identity._SHIFT_DAYS.values()), 5200)
        with patch.object(life, '_EVENTS_CACHE_LIMIT', 0), patch.object(life, 'iter_events', wraps=life.iter_events) as read:
            self.assertEqual(len(identity.recent_shifts(3)), 3)
            read.assert_called_once()

    def test_unhashable_kind_matches_canonical_failure_boundary(self):
        self.assertEqual(len(identity.recent_shifts(3)), 3)
        (self.root / 'other.jsonl').write_bytes(b'{"kind":[]}\n')
        with self.assertRaises(TypeError):
            reference()
        self.assertEqual(identity.recent_shifts(3), [])


def benchmark():
    """Cold = empty Python caches. No disk-cache flush, application or model."""
    with TemporaryDirectory() as tmp, patch.dict(os.environ, PRAXIS_EVENTS_CACHE='on'), \
            patch.multiple(life, EVENTS_DIR=Path(tmp), _EVENTS_CACHE={}, _EVENTS_CACHE_LIMIT=128 << 20), \
            patch.object(identity, '_SHIFT_DAYS', {}):
        journal(Path(tmp), 30, 2000)
        print('bytes:', sum(path.stat().st_size for path in life._event_paths()))
        results = {'canonical': ([], []), 'identity': ([], [])}
        for trial in range(6):
            for label in list(results)[::1 if trial % 2 else -1]:
                read = reference if label == 'canonical' else identity.recent_shifts
                life._EVENTS_CACHE.clear()
                identity._SHIFT_DAYS.clear()
                for i in range(6):
                    start = perf_counter()
                    out = read(3)
                    results[label][i > 0].append((perf_counter()-start)*1000)
                    assert [item['id'] for item in out] == ['evt-54000', 'evt-56000', 'evt-58000']
        for label, (cold, warm) in results.items():
            print(label, 'cold ms (6):', round(median(cold), 3), 'warm ms (30):', round(median(warm), 3))


if __name__ == '__main__':
    benchmark()
