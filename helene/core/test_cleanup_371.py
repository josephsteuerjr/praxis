import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import selfdev


class Cleanup(unittest.TestCase):
    def test_only_a_verified_clean_tree_can_be_reaped(self):
        def result(code=0, out='', err=''):
            return subprocess.CompletedProcess([], code, out, err)
        with (tempfile.TemporaryDirectory() as tmp, patch.object(selfdev, 'worktree_path', return_value=Path(tmp)),
              patch.object(selfdev.gate, 'proposal')):
            for observation in [result(128), result(out='?? work'), result(err='unreadable'),
                                OSError(), subprocess.TimeoutExpired('git', 5)]:
                with self.subTest(observation=observation), patch.object(selfdev, '_git', side_effect=[observation]) as git:
                    self.assertFalse(selfdev._cleanup('aa', True, spare_live_work=True))
                    self.assertEqual(git.call_count, 1)
            for code in (0, 128):
                with patch.object(selfdev, '_git', side_effect=[result(), result(code), result()]) as git:
                    self.assertEqual(selfdev._cleanup('aa', True, spare_live_work=True), not code)
                    self.assertEqual(git.call_args_list[1].args, ('worktree','remove',tmp))
                    self.assertEqual(git.call_count, 2 if code else 3)
