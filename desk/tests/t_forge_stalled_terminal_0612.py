"""Recorded worker outcomes that ended without a result are finished for the Tasks view.

The core counts `stalled` and `timed_out` as terminal (forge._TERMINAL_AGENT_STATES,
forge_recovery.TERMINAL). The owner's reader has to agree: a closed task whose workers
ended that way belongs with recent tasks, not in the active set.

No models, credentials, live profiles or application service. Run from root:
python desk/tests/t_forge_stalled_terminal_0612.py
"""
from __future__ import annotations
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'desk'), str(ROOT / 'helene/core')]
from deskd import forge_reader as reader


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


class StalledWorkersAreFinished(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='.forge-0612-')
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def unit(self, task, unit, *, result=None, request=None):
        folder = self.base / 'memory/.forge/tasks' / task
        put(folder / 'task.json', {'id': task, 'goal': 'Ended without a result', 'status': 'done', 'created': task})
        directory = folder / 'agents' / unit
        put(directory / 'request.json', {'task_id': task, 'id': unit, 'status': 'running', **(request or {})})
        if result is not None:
            put(directory / 'result.json', {'status': result})
        return directory

    def test_stalled_and_timed_out_workers_leave_the_active_set(self):
        for n, status in enumerate(('stalled', 'timed_out')):
            directory = self.unit(f'task-{n}', 'agent-one', result=status)
            row = reader.task_detail(self.base, f'task-{n}')['agents'][0]
            self.assertEqual(row['status'], status)
            self.assertEqual(row['process_liveness'], 'unknown', 'a result is not process evidence')
        page = reader.activity(self.base)
        self.assertEqual(page['active'], [], 'closed tasks with ended workers are not active work')
        self.assertEqual(sorted(r['id'] for r in page['recent']), ['task-0', 'task-1'])
        self.assertIsNone(page['next_cursor'])

    def test_mixed_team_stays_active_only_for_the_unfinished_worker(self):
        self.unit('mixed', 'agent-ended', result='stalled')
        self.unit('mixed', 'agent-live')
        self.unit('mixed', 'agent-lost', result='lost')
        page = reader.activity(self.base)
        self.assertEqual([r['id'] for r in page['active']], ['mixed'])
        self.assertEqual(page['recent'], [])

    def test_unfinished_outcomes_are_still_active(self):
        for n, (status, request) in enumerate((('unknown', {}), ('running', {}), ('queued', {'status': 'queued'}))):
            self.unit(f'open-{n}', 'agent-one', request={'status': status, **request})
        # An unproven Stop is not discharged by any recorded outcome, finished or not.
        for n, result in enumerate(('stalled', 'timed_out', 'done')):
            directory = self.unit(f'stop-{n}', 'agent-one', result=result)
            put(directory / 'stop.json', {'state': 'pending', 'requested_by': 'root'})
            row = reader.task_detail(self.base, f'stop-{n}')['agents'][0]
            self.assertEqual(row['status'], 'stop_pending')
            self.assertFalse(row['custody_recovered'])
        page = reader.activity(self.base)
        self.assertEqual(sorted(r['id'] for r in page['active']),
                         ['open-0', 'open-1', 'open-2', 'stop-0', 'stop-1', 'stop-2'])
        self.assertEqual(page['recent'], [])


if __name__ == '__main__':
    unittest.main()
