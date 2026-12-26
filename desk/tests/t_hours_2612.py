"""Synthetic owner timeline: only an independent hour is a chat event."""
from pathlib import Path
from unittest.mock import patch
import json
import tempfile
import unittest
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from deskd import readers


def fixture(root):
    state = root/'memory/.state'
    state.mkdir(parents=True)
    turns, pulses = [], []
    for i in range(8):
        rid = f'run-20261226T0{i}0000Z-ab123456'
        ctx = dict(run_id=rid, hourly_pulse_id=f'pulse_{i}', principal_id='praxis:self',
                   kind='task_window', scope='owner', goal='PRIVATE')
        if i == 4: ctx['scope']='group'
        if i == 5: ctx['origin_chat_id']='window-12341234'
        if i == 6: ctx['hourly_pulse_id']=None
        if i == 7: ctx['run_id']='other'
        d = root/'memory/runs/2026-12'/rid
        d.mkdir(parents=True)
        data = dict(created_at=f'2026-12-26T0{i}:00:00Z', context=ctx, recap='PRIVATE',
                    status='failed' if i==2 else 'done')
        (d/'manifest.json').write_text(json.dumps(data), encoding='utf8')
        if i != 2: turns.append(json.dumps(dict(kind='task_window', run_id=rid, out='PRIVATE')))
        if i: pulses.append(dict(window_run_id=rid, detail='PRIVATE'))
    (state/'social_pulse.json').write_text(json.dumps(dict(runs=pulses)),encoding='utf8')
    (state/'turns.jsonl').write_text('\n'.join(turns),encoding='utf8')
    return [dict(timestamp='2026-12-26T01:15:00Z',text='Проверь смету утром.'),
            dict(timestamp='2026-12-26T03:15:00Z',text='В смете дважды учли доставку.',outgoing=True)]


class Timeline(unittest.TestCase):
    def test_read_only_wakes(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            messages=fixture(root)
            def snapshot(): return {x:x.read_bytes() for x in root.rglob('*') if x.is_file()}
            original=snapshot()
            with patch.object(readers,'tree',return_value=root), patch.object(readers,'chat_tail',return_value=messages):
                rows=readers.window_timeline(20)
                self.assertEqual(readers.window_timeline(20),rows)
                self.assertEqual([r.get('outcome') for r in rows],['done','done',None,'failed','done',None])
                self.assertEqual([r for r in rows if not r.get('system')],messages)
                self.assertNotIn('PRIVATE',str(rows))
                self.assertEqual(snapshot(),original)
                manifest=next((root/'memory/runs/2026-12').glob('*T020000Z*/manifest.json'))
                manifest.write_text('bad',encoding='utf8')
                self.assertEqual(len(readers.window_timeline(20)),5)
                # The limit counts confirmed hours, not rejected task candidates.
                # chat_tail is mocked above and returns both messages even at n=1.
                self.assertEqual(readers.window_timeline(1), [messages[0], rows[4], messages[1]])

if __name__=='__main__': unittest.main()
