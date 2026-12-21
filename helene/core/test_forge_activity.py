"""STATE needs one current Forge fact, even under turnover and concurrent reads."""
import contextlib
import contextvars
import json
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import agent
import forge
import pre_model_timing


class ForgeActivity(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.tasks = self.root / 'tasks'
        stack.enter_context(patch.object(forge, 'TASKS_DIR', self.tasks))
        stack.enter_context(patch.object(forge, '_activity_hint', None))
        self.upstream = stack.enter_context(patch.object(forge, 'upstream_line', return_value=''))
        self.units = stack.enter_context(patch.object(forge, '_units', return_value=[]))

    def put(self, i, status):
        directory = self.tasks / f'code-{i:08x}'
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'task.json'
        path.write_text(json.dumps({'id': directory.name, 'status': status, 'goal': 'PRIVATE'}))
        return path

    def test_flag_matches_detail_without_units_and_rechecks_on_change(self):
        def check(want):
            expected = bool(forge.state_line())
            self.units.reset_mock()
            self.assertIs(forge.has_activity(), expected)
            self.assertIs(expected, want)
            self.units.assert_not_called()
        check(False)
        for status in ('active', 'submitted', 'lost', 'done', 'abandoned', 'active'):
            path = self.put(1, status)
            check(status in ('active', 'submitted', 'lost'))
        path.unlink()
        check(False)
        self.upstream.return_value = 'unseen change'
        check(True)
        self.upstream.return_value = ''
        check(False)
        self.upstream.side_effect = OSError()
        check(False)

    def test_one_open_for_hit_one_pass_for_miss_new_task_visible(self):
        for i in range(25):
            self.put(i, 'done')
        self.put(8, 'active')
        self.assertTrue(forge.has_activity())
        with patch.object(forge, 'open', wraps=open, create=True) as read:
            self.assertTrue(forge.has_activity())
            self.assertEqual(read.call_count, 1)
            self.put(8, 'done')
            read.reset_mock()
            self.assertFalse(forge.has_activity())
            opened = [call.args[0] for call in read.call_args_list]
            self.assertEqual(len(set(opened)), 25)
            self.assertEqual(len(opened), 25)
        self.put(19, 'submitted')
        self.assertTrue(forge.has_activity())
        self.put(19, 'done')
        self.put(4, 'lost')
        self.assertTrue(forge.has_activity())
        with patch.object(forge, 'TASKS_DIR', self.root / 'other'):
            self.assertFalse(forge.has_activity())
        self.units.assert_not_called()

    def test_damaged_and_redirected_cards_cannot_keep_a_positive_alive(self):
        path = self.put(1, 'active')
        self.assertTrue(forge.has_activity())
        for data in ('{', '[]', '{"status": []}', '{"id":"other","status":"active"}'):
            path.write_text(data)
            self.assertFalse(forge.has_activity())
        self.put(1, 'active')
        outside = self.root / 'outside'
        path.rename(outside)
        path.symlink_to(outside)
        self.assertFalse(forge.has_activity())
        path.unlink()
        path.parent.rmdir()
        folder = self.root / 'external'
        folder.mkdir()
        outside.rename(folder / 'task.json')
        path.parent.symlink_to(folder, target_is_directory=True)
        self.assertFalse(forge.has_activity())
        self.put(2, 'active')
        with patch.object(forge, 'open', create=True, side_effect=PermissionError()):
            self.assertFalse(forge.has_activity())
        self.assertTrue(forge.has_activity())

    def test_concurrent_reads_never_reuse_a_closed_result(self):
        self.put(1, 'active')
        with ThreadPoolExecutor(max_workers=4) as readers:
            for status, expected in [('active', True), ('done', False), ('lost', True)]:
                self.put(1, status)
                self.assertEqual(list(readers.map(lambda _: forge.has_activity(), range(16))),
                                 [expected] * 16)
        self.units.assert_not_called()

    def test_state_uses_only_typed_activity_and_separate_substage(self):
        self.put(1, 'active')
        with patch.object(forge, 'state_line', side_effect=AssertionError) as detail, \
                patch.object(agent.capabilities, 'state_snapshot', return_value={}), \
                patch.object(agent.llm, 'snapshot', return_value={}), \
                patch.object(agent.serverd_client, 'available', return_value=False), \
                patch.object(agent.body_client, 'available', return_value=False), \
                patch.object(agent.selfgit, 'recent', return_value=[]), \
                patch.object(agent, '_durable_runs_counts', return_value={}), \
                patch.object(pre_model_timing, '_SUBSTAGES', contextvars.ContextVar(
                    'isolated_test_timing', default=None)):
            timer = pre_model_timing.start()
            block = agent.build_state_block(split_counters=True, split_tail=True)
            timings = pre_model_timing.payload(timer)['substages_ms']
        rows = [json.loads(line) for line in block.splitlines()[1:]]
        self.assertEqual([row for row in rows if row['fact'] == 'forge'],
                         [{'fact': 'forge', 'active': True}])
        self.assertNotIn('PRIVATE', block)
        self.assertNotIn('state.forge', block)
        self.assertTrue({'state.forge', 'state.loops', 'state.perception', 'state.selfdev'} <= set(timings))
        detail.assert_not_called()
        self.units.assert_not_called()
