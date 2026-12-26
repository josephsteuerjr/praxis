"""Observed counts, partial tariffs and no profile secrets, independent of a provider."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deskd import usage, spend, readers, frame_cuts


def sample(tree):
    root = tree / 'memory' / '.state'
    root.mkdir(parents=True, exist_ok=True)
    day = usage._clock(tree)[0].isoformat()
    hit = dict(schema=2, calls=1, measured_calls=1, cache_known_calls=1,
               cache_known_input=30, cache_known_read=17, cache_read=17, out=4, **{'in':13})
    miss = dict(schema=2, calls=1, measured_calls=1, cache_known_calls=1,
                cache_known_input=20, cache_known_read=0, cache_zero_calls=1, cache_read=0, out=4, **{'in':20})
    unknown = dict(schema=2, calls=1, measured_calls=1, cache_known_calls=0, out=5, **{'in':90})
    row = dict(hit, calls=3, measured_calls=3, cache_known_calls=2, cache_zero_calls=1,
               cache_known_input=50, out=13, models={'known':hit,'explicit zero':miss,'<no cache>':unknown}, **{'in':123})
    (root/'usage.json').write_text(json.dumps({day: {'voice':row}}), 'utf8')
    (root.parent/'llm.json').write_text(json.dumps({'api_key':'DO NOT ECHO', 'pricing': {
        'known':{'in_per_1m':1,'out_per_1m':3,'cache_read_per_1m':0}}}), 'utf8')
    (root/'appetite.json').write_text(json.dumps({'promise':{'daily_cost':1},
        'owner_request':{'raw':'DO NOT ECHO','ts':2}, 'interpretation':{'ts':1}}), 'utf8')
    return usage.statistics(tree)


class Coverage(unittest.TestCase):
    def test_today_partial_cost_and_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = sample(Path(tmp))
        self.assertNotIn('DO NOT ECHO', json.dumps(data))
        self.assertTrue(data['request_pending'])
        self.assertEqual(data['daily_cost_pledge'], 1)
        self.assertEqual(data['cost']['status'], 'partial')
        self.assertAlmostEqual(data['cost']['subtotal'], .000025)
        self.assertEqual(data['today_total']['cache_percent'], 34)
        self.assertEqual(data['today_total']['input_tokens'], 140)
        self.assertIsNone(data['week_total']['fresh_input_tokens'])
        self.assertEqual([r['cache_percent'] for r in data['models']], [56.7,0,None])

    def test_mixed_log_rotation_and_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            state = tree/'memory'/'.state'; state.mkdir(parents=True)
            hit = {'in':13,'cache_read':17,'out':7}
            rows = [dict(measured=hit), dict(measured={'in':90,'out':6}), dict(ok=False, measured={}),
                    dict(cached=0, out=0, **{'in':10})]
            for suffix, batch in (('.1',rows[:1]), ('',rows[1:])):
                (state/('llm_calls.jsonl'+suffix)).write_text('\n'.join(json.dumps(dict(row,ts=time.time(),role='voice')) for row in batch),'utf8')
            with patch.object(readers,'tree',return_value=tree), patch.object(readers,'config_path', return_value=None), \
                 patch.object(readers,'_room_titles',return_value={}), patch.object(readers,'chat_titles',return_value={}):
                out = spend.collect(tree)['summary']
                self.assertIsNone(readers.pulse()['cache_now'])
            self.assertEqual(out['calls'],4)
            self.assertEqual(out['errors'],1)
            self.assertEqual(out['cache_known_calls'],1)
            self.assertAlmostEqual(out['cache_ratio'],17/30)
            self.assertEqual(out['total_tokens'],143)
            (tree/'events.jsonl').write_text('\n'.join(json.dumps(dict(kind='model_completed',usage=r.get('measured',{}))) for r in rows),'utf8')
            cut = frame_cuts.group(frame_cuts.calls_from_run(tree),'role')[0]
            self.assertEqual(cut['cache_known_calls'],1)
            self.assertEqual(cut['cache_ratio'],.567)

    def test_legacy_and_absent_are_not_explicit_misses(self):
        row = usage._row([{'schema':2,'calls':1,'in':0,'out':0,'measured_calls':0}])
        self.assertIsNone(row['cache_percent'])
        self.assertIsNone(row['total_tokens'])
        self.assertIsNone(usage._row([{'schema':2,'calls':1,'cache_read':0,'in':10}])['cache_percent'])
